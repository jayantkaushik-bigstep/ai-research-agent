"""read node (RP-11).

Behaviours (listed first, per testing rules; the provider tests cover fetch, search and
embeddings on their own, so none of them can absorb these node-level cases):
- a failed fetch (error result, unexpected exception, or a real `SafeFetcher` refusing an HTTP
  error or a private address) is dropped and never appears in evidence or sources
- passages are ranked by cosine similarity to the section title + subtopics; evidence ids
  follow that order (ties keep search order), every passage carries its page's `source_key`,
  and evidence ids are content hashes, so a re-read keeps each passage's id; logs carry no URL
  or page text
- a passage repeated word for word on a page is cited once
- caps: at most 12 passages from at most 5 sources, each passage at most 800 characters, and
  at most 40 passages per page embedded; `sources` holds exactly the pages the evidence cites
- fetches run at most 4 at a time
- zero usable sources (no candidates, every fetch failed, or only text too short to cite) →
  section `insufficient_sources` with a visible note and no evidence
- `source_key` is stable for the same URL and differs between URLs
- passage splitting: paragraphs packed up to 800 characters, long paragraphs cut at a sentence
  end, tiny fragments dropped
"""

import asyncio
import logging
import math
from collections.abc import Sequence

import pytest
import respx

from app.agents.research.nodes import read
from app.agents.research.nodes.read import (
    FETCH_CONCURRENCY,
    INSUFFICIENT_SOURCES_NOTE,
    MAX_PASSAGES,
    MAX_PASSAGES_PER_SOURCE,
    MAX_SOURCES,
    MIN_PASSAGE_CHARS,
    PASSAGE_CHARS,
    evidence_id,
    read_section,
    source_key,
    split_passages,
)
from app.agents.research.state import Candidate, OutlineSection, SourceRecord
from app.db.models import SectionStatus
from app.providers.embeddings import FakeEmbedder
from app.providers.fetch import FetchResult, SafeFetcher
from tests.providers.test_fetch import PUBLIC_IP, resolver

SECTION = OutlineSection(
    id="sec1", title="Battery safety", subtopics=["thermal runaway", "dendrites"], queries=["q"]
)


def page(word: str, chars: int = 300) -> str:
    """Synthetic page text, long enough to cite, made of `word` sentences."""
    sentences = (f"{word.capitalize()} fact {i} is described here. " for i in range(chars))
    text = ""
    for sentence in sentences:
        if len(text) >= chars:
            break
        text += sentence
    return text[:chars].strip()


def cand(url: str, title: str | None = "T") -> Candidate:
    return Candidate(url=url, domain=url.split("/")[2], title=title)


class FakeFetcher:
    """Serves page text (str), a failed result (None) or raises (Exception) per URL, and
    records how many fetches ran at the same time."""

    def __init__(self, pages: dict[str, str | None | Exception]) -> None:
        self.pages = pages
        self.active = 0
        self.peak = 0
        self.closed = False

    async def __aenter__(self) -> "FakeFetcher":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.closed = True

    async def fetch(self, url: str) -> FetchResult:
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            for _ in range(3):  # let the other fetches start, as real I/O would
                await asyncio.sleep(0)
            body = self.pages[url]
            if isinstance(body, Exception):
                raise body
            if body is None:
                return FetchResult(url=url, ok=False, error="http_error", http_status=500)
            return FetchResult(url=url, ok=True, text=body)
        finally:
            self.active -= 1


class ScoreEmbedder(FakeEmbedder):
    """The query embeds to [1, 0]; a passage containing word w embeds so that its cosine
    similarity to the query is `scores[w]`."""

    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for text in texts:
            s = next(v for w, v in self.scores.items() if w.capitalize() in text)
            out.append([s, math.sqrt(1 - s * s)])
        return out


class RecordingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        self.embedded: list[str] = []
        self.queries: list[str] = []

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.embedded += texts
        return super().embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return super().embed_query(text)


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    """Install a fetcher and an embedder for the read node; returns them."""

    def _install(fetcher: object, embedder: FakeEmbedder | None = None):
        embedder = embedder or RecordingEmbedder()
        monkeypatch.setattr(read, "open_fetcher", lambda: fetcher)
        monkeypatch.setattr(read, "get_embedder", lambda: embedder)
        return fetcher, embedder

    return _install


async def test_failed_fetch_is_never_cited(install, caplog: pytest.LogCaptureFixture) -> None:
    pages = {
        "https://ok.test/a": page("alpha"),
        "https://down.test/b": None,
        "https://broken.test/c": RuntimeError("parser crashed"),
        "https://ok2.test/d": page("delta"),
    }
    fetcher, _ = install(FakeFetcher(pages))
    caplog.set_level(logging.DEBUG)
    out = await read_section({"section": SECTION, "candidates": [cand(u) for u in pages]})

    # Logs carry ids and counts, never URLs or page text (Contract 6).
    assert "sec1" in caplog.text
    assert not any(marker in caplog.text for marker in (".test", "Alpha", "parser crashed"))
    good = {source_key("https://ok.test/a"), source_key("https://ok2.test/d")}
    assert set(out["sources"]) == good
    assert {e.source_key for e in out["evidence"]} == good
    assert "sections" not in out
    assert fetcher.closed


async def test_real_safe_fetcher_refusals_are_never_cited(install) -> None:
    """Through the real `SafeFetcher`: an HTTP error and a private address are dropped."""
    hosts = {"good.test": [PUBLIC_IP], "bad.test": [PUBLIC_IP], "evil.test": ["10.0.0.5"]}
    plain = {"content-type": "text/plain; charset=utf-8"}
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as http:
        http.get(url__regex=r"/a$").respond(200, text=page("alpha"), headers=plain)
        http.get(url__regex=r"/b$").respond(500, text="error", headers=plain)
        install(SafeFetcher(resolver=resolver(hosts)))
        candidates = [cand(f"http://{h}/{p}") for h, p in zip(hosts, "abc", strict=True)]
        out = await read_section({"section": SECTION, "candidates": candidates})
    assert list(out["sources"]) == [source_key("http://good.test/a")]
    assert out["sources"][source_key("http://good.test/a")] == SourceRecord(
        source_key=source_key("http://good.test/a"),
        url="http://good.test/a",
        domain="good.test",
        title="T",
    )


async def test_passages_ranked_by_similarity_with_stable_ids(install) -> None:
    pages = {
        "https://a.test/": page("low"),
        "https://b.test/": page("high"),
        "https://c.test/": page("mid"),
        "https://d.test/": page("even"),  # ties with "mid": search order decides
    }
    candidates = [cand(u) for u in pages]
    install(FakeFetcher(pages), ScoreEmbedder({"low": 0.1, "high": 0.9, "mid": 0.5, "even": 0.5}))
    out = await read_section({"section": SECTION, "candidates": candidates})

    order = ["b", "c", "d", "a"]
    evidence = out["evidence"]
    assert [e.source_key for e in evidence] == [source_key(f"https://{x}.test/") for x in order]
    assert [e.text for e in evidence] == [pages[f"https://{x}.test/"] for x in order]
    assert [e.id for e in evidence] == [evidence_id(e.source_key, e.text) for e in evidence]

    # Re-read with the ranking reversed (as a section edit might): each passage keeps its id,
    # so an id cited in an earlier draft can't come to mean a different passage.
    install(FakeFetcher(pages), ScoreEmbedder({"low": 0.9, "high": 0.1, "mid": 0.5, "even": 0.5}))
    again = await read_section({"section": SECTION, "candidates": candidates})
    assert [e.text for e in again["evidence"]][0] == page("low")
    assert {e.id: e.text for e in again["evidence"]} == {e.id: e.text for e in evidence}


async def test_repeated_passage_cited_once(install) -> None:
    passage = page("alpha", PASSAGE_CHARS - 10)
    pages = {"https://a.test/": f"{passage}\n{passage}"}  # a page repeating itself word for word
    install(FakeFetcher(pages))
    out = await read_section({"section": SECTION, "candidates": [cand("https://a.test/")]})
    assert [e.text for e in out["evidence"]] == [passage]


async def test_ranking_query_is_title_and_subtopics(install) -> None:
    _, embedder = install(FakeFetcher({"https://a.test/": page("alpha")}))
    await read_section({"section": SECTION, "candidates": [cand("https://a.test/")]})
    assert embedder.queries == ["Battery safety: thermal runaway; dendrites"]


WORDS = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"]


async def test_source_cap_keeps_best_sources_and_fetch_concurrency(install) -> None:
    # 8 one-passage pages; the later in search order, the more relevant.
    pages = {f"https://{w}.test/": page(w) for w in WORDS}
    scores = {w: 0.1 + 0.1 * i for i, w in enumerate(WORDS)}
    fetcher, _ = install(FakeFetcher(pages), ScoreEmbedder(scores))
    out = await read_section({"section": SECTION, "candidates": [cand(u) for u in pages]})

    best = [source_key(f"https://{w}.test/") for w in reversed(WORDS)][:MAX_SOURCES]
    assert [e.source_key for e in out["evidence"]] == best
    assert list(out["sources"]) == best  # exactly the cited pages
    assert fetcher.peak == FETCH_CONCURRENCY  # 8 fetches, never more than 4 at once


async def test_passage_caps(install) -> None:
    pages = {f"https://{w}.test/": page(w, 3000) for w in WORDS[:3]}
    pages["https://huge.test/"] = page("huge", PASSAGE_CHARS * (MAX_PASSAGES_PER_SOURCE + 20))
    _, embedder = install(FakeFetcher(pages))
    out = await read_section({"section": SECTION, "candidates": [cand(u) for u in pages]})

    evidence = out["evidence"]
    assert len(evidence) == MAX_PASSAGES
    assert len({e.id for e in evidence}) == MAX_PASSAGES
    assert all(len(e.text) <= PASSAGE_CHARS for e in evidence)
    assert {e.source_key for e in evidence} == set(out["sources"])
    assert len(out["sources"]) <= MAX_SOURCES
    assert len([t for t in embedder.embedded if "Huge" in t]) == MAX_PASSAGES_PER_SOURCE


@pytest.mark.parametrize(
    "pages",
    [
        {},
        {"https://a.test/": None, "https://b.test/": RuntimeError("boom")},
        {"https://a.test/": "Too short to cite."},
    ],
    ids=["no-candidates", "all-fetches-failed", "only-tiny-text"],
)
async def test_zero_usable_sources_marks_section(install, pages) -> None:
    _, embedder = install(FakeFetcher(pages))
    out = await read_section(
        {"section": SECTION, "candidates": [cand(u) for u in pages], "report_id": "r1"}
    )
    assert out["evidence"] == []
    assert "sources" not in out
    draft = out["sections"]["sec1"]
    assert (draft.section_id, draft.title) == ("sec1", "Battery safety")
    assert draft.status == SectionStatus.insufficient_sources
    assert draft.note == INSUFFICIENT_SOURCES_NOTE
    assert draft.sentences == [] and draft.evidence == []
    assert embedder.embedded == []


def test_source_key_stable_per_url() -> None:
    key = source_key("https://a.test/page")
    assert key == source_key("https://a.test/page")
    assert key != source_key("https://a.test/other")
    assert key.startswith("sk_") and len(key) == len("sk_") + 16


def test_split_passages() -> None:
    para1 = "A first short paragraph of about sixty characters in all."
    para2 = "A second   short paragraph,\tof about sixty characters too."
    sentences = " ".join(f"Sentence number {i} says something useful." for i in range(40))
    text = f"{para1}\n\n   \n{para2}\n{sentences}\nTiny."
    passages = split_passages(text)

    assert all(MIN_PASSAGE_CHARS <= len(p) <= PASSAGE_CHARS for p in passages)
    # short paragraphs packed together, inner whitespace collapsed
    assert passages[0] == f"{para1}\nA second short paragraph, of about sixty characters too."
    # the long paragraph is cut at sentence ends, so no passage stops mid-sentence
    assert all(p.endswith(".") for p in passages)
    assert " ".join(passages).replace("\n", " ").count("Sentence number") == 40


def test_split_passages_hard_cut_without_spaces() -> None:
    assert split_passages("x" * (PASSAGE_CHARS * 2 + 100)) == [
        "x" * PASSAGE_CHARS,
        "x" * PASSAGE_CHARS,
        "x" * 100,
    ]
