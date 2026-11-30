"""read node (RP-11): candidate URLs → the ranked evidence passages a section may cite.

Input (part of the section worker's state, wired by T15), a `ReadInput`: the `OutlineSection`
and the search node's `candidates`.

1. Fetch every candidate through the SSRF-safe `SafeFetcher` (with the shared page cache), at
   most `FETCH_CONCURRENCY` at a time (Contract 4). A failed fetch is dropped here and can never
   be cited (Contract 1); an unexpected error in one fetch only skips that source (Contract 5).
2. Split each page into passages of up to `PASSAGE_CHARS` characters on paragraph and sentence
   boundaries, embed them, and rank them by cosine similarity to the section title + subtopics.
3. Keep the best passages, at most `MAX_PASSAGES` from at most `MAX_SOURCES` sources.

Output: `{"evidence": [Evidence, ...], "sources": {source_key: SourceRecord}}`, evidence in rank
order. An evidence id is a hash of the passage's source and text, so reading the same page again
(e.g. for a section edit) gives the same passage the same id, and an id from an earlier draft can
never point at a different passage. Every passage carries the `source_key` (URL hash) of the
fetched page it came from, from here on; `sources` holds exactly the pages the evidence came
from and merges into `ResearchState.sources`. With no usable source the output is instead
`{"evidence": [], "sections": {id: SectionDraft(status=insufficient_sources, note=...)}}`: the
section shows a note and is never sent to the writer.

Page text is untrusted data (Contract 4): it is only split, embedded and passed on; the write
node puts it inside `<evidence>` delimiters.
"""

import asyncio
import hashlib
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import NotRequired, TypedDict

from app.agents.research.state import (
    Candidate,
    Evidence,
    OutlineSection,
    SectionDraft,
    SourceRecord,
)
from app.db.models import SectionStatus
from app.db.repositories.fetch_cache import PostgresPageCache
from app.db.session import get_sessionmaker
from app.providers.embeddings import get_embedder
from app.providers.fetch import FetchResult, SafeFetcher, url_hash

logger = logging.getLogger(__name__)

FETCH_CONCURRENCY = 4
PASSAGE_CHARS = 800
# Shorter passages (a stray heading or caption) carry no citable claim and would rank well on
# keyword overlap alone, so they are dropped.
MIN_PASSAGE_CHARS = 80
# Bounds the embedding work on a very long page; its first passages are the ones used.
MAX_PASSAGES_PER_SOURCE = 40
MAX_SOURCES = 5
MAX_PASSAGES = 12
SOURCE_KEY_PREFIX = "sk_"
SOURCE_KEY_HEX_CHARS = 16
EVIDENCE_ID_HEX_CHARS = 10
INSUFFICIENT_SOURCES_NOTE = (
    "No usable sources were found for this section, so it was left unwritten rather than "
    "written without citations."
)

_SENTENCE_END = re.compile(r"[.!?][\"')\]]?\s")


class ReadInput(TypedDict):
    section: OutlineSection
    candidates: list[Candidate]
    report_id: NotRequired[str]
    # Raised for a "more detail" edit (RP-16); MAX_PASSAGES otherwise.
    max_passages: NotRequired[int]


class ReadOutput(TypedDict, total=False):
    evidence: list[Evidence]
    sources: dict[str, SourceRecord]
    sections: dict[str, SectionDraft]


@dataclass(frozen=True)
class _Passage:
    candidate: Candidate
    text: str


def source_key(url: str) -> str:
    """Stable id of a source in state: the same URL always gets the same key."""
    return SOURCE_KEY_PREFIX + url_hash(url)[:SOURCE_KEY_HEX_CHARS]


def evidence_id(key: str, text: str) -> str:
    """Stable id of a passage: the same text from the same source always gets the same id."""
    digest = hashlib.sha256(f"{key}\n{text}".encode()).hexdigest()
    return "e" + digest[:EVIDENCE_ID_HEX_CHARS]


def open_fetcher() -> SafeFetcher:
    """A safe fetcher backed by the shared Postgres page cache. Tests replace this."""
    return SafeFetcher(cache=PostgresPageCache(get_sessionmaker()))


async def read_section(state: ReadInput) -> ReadOutput:
    section = state["section"]
    candidates = state["candidates"]
    async with open_fetcher() as fetcher:
        results = await _fetch_all(fetcher, candidates)

    passages = [
        _Passage(candidate, text)
        for candidate, result in zip(candidates, results, strict=True)
        if result.ok and result.text
        for text in split_passages(result.text)[:MAX_PASSAGES_PER_SOURCE]
    ]
    fetched = sum(1 for r in results if r.ok)
    # Ids and counts only: URLs and page text are untrusted content (Contract 6).
    log_args = (len(candidates), fetched, state.get("report_id"), section.id)
    if not passages:
        logger.warning(
            "read: no usable source (%d candidates, %d fetched), report_id=%s section_id=%s",
            *log_args,
        )
        return {"evidence": [], "sections": {section.id: _insufficient(section)}}

    embedder = get_embedder()
    query = await embedder.aembed_query(section_query(section))
    vectors = await embedder.aembed_documents([p.text for p in passages])
    scores = [cosine(query, v) for v in vectors]
    # sorted() is stable, so equal scores keep search rank, then page order.
    ranked = [passages[i] for i in sorted(range(len(passages)), key=lambda i: -scores[i])]

    max_passages = state.get("max_passages", MAX_PASSAGES)
    evidence: list[Evidence] = []
    sources: dict[str, SourceRecord] = {}
    for passage in ranked:
        key = source_key(passage.candidate.url)
        passage_id = evidence_id(key, passage.text)
        if any(e.id == passage_id for e in evidence):  # a page repeating a passage word for word
            continue
        if key not in sources:
            if len(sources) == MAX_SOURCES:
                continue
            sources[key] = SourceRecord(
                source_key=key,
                url=passage.candidate.url,
                domain=passage.candidate.domain,
                title=passage.candidate.title,
            )
        evidence.append(Evidence(id=passage_id, source_key=key, text=passage.text))
        if len(evidence) == max_passages:
            break

    logger.info(
        "read: %d passages from %d sources (%d candidates, %d fetched), report_id=%s section_id=%s",
        len(evidence),
        len(sources),
        *log_args,
    )
    return {"evidence": evidence, "sources": sources}


async def _fetch_all(fetcher: SafeFetcher, candidates: list[Candidate]) -> list[FetchResult]:
    gate = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def fetch_one(url: str) -> FetchResult:
        async with gate:
            try:
                return await fetcher.fetch(url)
            except Exception as exc:  # noqa: BLE001 - one broken page must not fail the section
                logger.warning("read: fetch raised %s; source skipped", type(exc).__name__)
                return FetchResult(url=url, ok=False, error="unexpected_error")

    return list(await asyncio.gather(*(fetch_one(c.url) for c in candidates)))


def split_passages(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """Pack whole paragraphs into passages of at most `size` characters.

    A paragraph longer than `size` is cut at the last sentence end that keeps at least half a
    passage, else at the last space, else hard at `size`. Whitespace inside a paragraph is
    collapsed. Passages shorter than `MIN_PASSAGE_CHARS` are dropped.
    """
    pieces: list[str] = []
    for line in text.splitlines():
        paragraph = " ".join(line.split())
        while len(paragraph) > size:
            cut = _cut_point(paragraph, size)
            pieces.append(paragraph[:cut].rstrip())
            paragraph = paragraph[cut:].lstrip()
        if paragraph:
            pieces.append(paragraph)

    passages: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + 1 + len(piece) > size:
            passages.append(current)
            current = piece
        else:
            current = f"{current}\n{piece}" if current else piece
    if current:
        passages.append(current)
    return [p for p in passages if len(p) >= MIN_PASSAGE_CHARS]


def _cut_point(paragraph: str, size: int) -> int:
    window = paragraph[: size + 1]  # a sentence end's trailing space may sit at `size`
    ends = [m.end() for m in _SENTENCE_END.finditer(window) if m.end() >= size // 2]
    if ends:
        return min(ends[-1], size)
    space = window.rfind(" ")
    return space if space > 0 else size


def section_query(section: OutlineSection) -> str:
    """What passages are ranked against: the section title and its subtopics."""
    return f"{section.title}: {'; '.join(section.subtopics)}"


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _insufficient(section: OutlineSection) -> SectionDraft:
    return SectionDraft(
        section_id=section.id,
        title=section.title,
        status=SectionStatus.insufficient_sources,
        note=INSUFFICIENT_SOURCES_NOTE,
    )
