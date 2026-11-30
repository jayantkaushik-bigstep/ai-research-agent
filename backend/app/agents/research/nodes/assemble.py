"""assemble node (RP-14): label sources, render sections, persist the report in one transaction.

Contract: runs after every section worker has finished (verify, or write in v1). Input is the
research state with `user_id`, `report_id`, `outline`, `sections` and `sources`; it returns no
state update. Sections are saved in outline order.

- **Stable global labels.** Every cited URL gets one label `S1..Sn` for the whole report, so the
  same URL cited in two sections shares a label. Labels already stored are never renumbered;
  a newly cited URL gets the next free number, in order of first citation (CLAUDE.md
  Contract 2). An uncited source is stored without a label.
- **Markers are ours.** A sentence renders as its text plus `[n]` for each source it cites.
  Brackets in the sentence text are escaped, so text can't pose as a citation. A citation whose
  source isn't in the state is dropped, and a sentence left with none is dropped (Contract 1).
- **Only changed sections get a new version.** A section whose title and rendered content match
  what is stored is left byte-identical (only its position may change); a changed or new one gets
  the next version, its source links and its claims. Sections no longer in the state are removed.
- **One transaction.** Sources, sections, section versions, links and claims are written
  together; on any error nothing is written and the previous version stays intact.
- **Re-ingest.** If the report is already in the knowledge base, the changed sections are
  re-ingested (`app.kb.ingest.ingest_report`, RP-39) in the same transaction, so the chunk swap
  is atomic with the section writes. `configurable["embedder"]` overrides the embedder.

The reference list (`references` / `render_references`) includes only sources cited by the
current sections.
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from langchain_core.runnables import RunnableConfig
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.research.state import ResearchState, SectionDraft, SourceRecord
from app.db.models import ClaimVerdict, SectionStatus
from app.db.repositories import reports
from app.db.repositories.reports import ClaimRow, CurrentSection, SectionRow, SourceRow
from app.db.session import get_sessionmaker
from app.kb.ingest import ingest_report
from app.quota import ReportNotFound

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reference:
    label: str
    url: str
    domain: str
    title: str | None


@dataclass(frozen=True)
class RenderedSection:
    id: uuid.UUID
    position: int
    title: str
    subtopics: list[str]
    content: str
    status: SectionStatus
    source_urls: list[str]
    claims: list[ClaimRow]


@dataclass(frozen=True)
class Assembly:
    sections: list[RenderedSection]
    labels: dict[str, str]  # url -> label, for every cited URL
    sources: list[SourceRow]


# ---------------------------------------------------------------- pure helpers


def label_number(label: str) -> int:
    return int(label[1:])


def assign_labels(existing: dict[str, str | None], cited_urls: Iterable[str]) -> dict[str, str]:
    """Stored labels kept as they are; each newly cited URL gets the next number, in order."""
    labels = {url: label for url, label in existing.items() if label}
    next_number = max((label_number(lbl) for lbl in labels.values()), default=0) + 1
    for url in cited_urls:
        if url not in labels:
            labels[url] = f"S{next_number}"
            next_number += 1
    return labels


def escape_markdown_brackets(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _sentence_citations(
    draft: SectionDraft, sources: dict[str, SourceRecord]
) -> list[tuple[str, list[str], ClaimVerdict, str | None]]:
    """(text, cited urls, verdict, note) per sentence that still cites a known source."""
    evidence_source = {e.id: e.source_key for e in draft.evidence}
    verdicts = {v.index: v for v in draft.verdicts}
    cited = []
    for index, sentence in enumerate(draft.sentences):
        keys = [evidence_source.get(eid) for eid in sentence.evidence_ids]
        urls = list(dict.fromkeys(sources[k].url for k in keys if k in sources))
        if not urls:
            continue  # no citation, no claim
        verdict = verdicts.get(index)
        cited.append(
            (
                sentence.text,
                urls,
                verdict.verdict if verdict else ClaimVerdict.unverified,
                verdict.note if verdict else None,
            )
        )
    return cited


def build_assembly(state: ResearchState, existing_labels: dict[str, str | None]) -> Assembly:
    """Labels and rendered content for every drafted section, in outline order."""
    sources_by_key = state.get("sources", {})
    drafts = state.get("sections", {})
    ordered = [s for s in state["outline"].sections if s.id in drafts]

    per_section = {s.id: _sentence_citations(drafts[s.id], sources_by_key) for s in ordered}
    cited_order = [url for s in ordered for _, urls, _, _ in per_section[s.id] for url in urls]
    labels = assign_labels(existing_labels, cited_order)

    rendered = []
    for position, outline_section in enumerate(ordered):
        draft = drafts[outline_section.id]
        citations = per_section[outline_section.id]
        parts = []
        claims = []
        for text, urls, verdict, note in citations:
            markers = "".join(
                f"[{label_number(labels[u])}]"
                for u in sorted(urls, key=lambda u: label_number(labels[u]))
            )
            parts.append(f"{escape_markdown_brackets(text)} {markers}")
            claims += [ClaimRow(text, url, verdict, note) for url in urls]
        content = " ".join(parts)
        if not content and draft.note:
            # e.g. insufficient_sources: a visible note instead of an empty section
            content = f"_{escape_markdown_brackets(draft.note)}_"
        rendered.append(
            RenderedSection(
                id=uuid.UUID(hex=outline_section.id),
                position=position,
                title=draft.title,
                subtopics=list(outline_section.subtopics),
                content=content,
                status=draft.status,
                source_urls=list(dict.fromkeys(u for _, urls, _, _ in citations for u in urls)),
                claims=claims,
            )
        )

    stored = set(existing_labels)
    sources = [
        SourceRow(url=s.url, domain=s.domain, title=s.title, label=labels.get(s.url))
        for s in sources_by_key.values()
        if s.url not in stored or (existing_labels[s.url] is None and s.url in labels)
    ]
    return Assembly(sections=rendered, labels=labels, sources=sources)


def references(
    sections: list[RenderedSection], labels: dict[str, str], sources: Iterable[SourceRecord]
) -> list[Reference]:
    """Sources cited by the given sections, by label number. Uncited sources are left out."""
    by_url = {s.url: s for s in sources}
    cited = {u for s in sections for u in s.source_urls}
    refs = [
        Reference(labels[u], u, by_url[u].domain, by_url[u].title)
        for u in cited
        if u in by_url and u in labels
    ]
    return sorted(refs, key=lambda r: label_number(r.label))


def render_references(refs: list[Reference]) -> str:
    lines = []
    for ref in refs:
        title = escape_markdown_brackets(ref.title or ref.domain)
        lines.append(f"[{label_number(ref.label)}] {title}. {ref.domain}. <{ref.url}>")
    return "\n\n".join(lines)


def changes(
    rendered: list[RenderedSection], current: dict[uuid.UUID, CurrentSection]
) -> tuple[list[RenderedSection], dict[uuid.UUID, int], list[uuid.UUID]]:
    """(changed or new sections, new positions of unchanged ones, removed section ids)."""
    changed, positions = [], {}
    for section in rendered:
        stored = current.get(section.id)
        if stored and stored.title == section.title and stored.content == section.content:
            if stored.position != section.position:
                positions[section.id] = section.position
        else:
            changed.append(section)
    kept = {s.id for s in rendered}
    removed = [section_id for section_id in current if section_id not in kept]
    return changed, positions, removed


# ---------------------------------------------------------------- node


async def assemble_report(state: ResearchState, config: RunnableConfig | None = None) -> dict:
    configurable = (config or {}).get("configurable", {})
    sessionmaker: async_sessionmaker[AsyncSession] = (
        configurable.get("sessionmaker") or get_sessionmaker()
    )
    user_id = uuid.UUID(state["user_id"])
    report_id = uuid.UUID(state["report_id"])
    feedback = state.get("feedback")

    async with sessionmaker() as session, session.begin():
        report = await reports.lock_report(session, user_id, report_id)
        if report is None:
            raise ReportNotFound(str(report_id))
        assembly = build_assembly(state, await reports.source_labels(session, report_id))
        current = await reports.current_sections(session, report_id)
        changed, positions, removed = changes(assembly.sections, current)
        targeted = {uuid.UUID(hex=i) for i in feedback.section_ids} if feedback else set()
        await reports.save_assembly(
            session,
            report_id,
            sources=assembly.sources,
            changed=[
                SectionRow(
                    id=s.id,
                    position=s.position,
                    title=s.title,
                    subtopics=s.subtopics,
                    content=s.content,
                    version=current[s.id].version + 1 if s.id in current else 1,
                    status=s.status,
                    change_request=feedback.instructions or None
                    if feedback and s.id in targeted
                    else None,
                    source_urls=s.source_urls,
                    claims=s.claims,
                )
                for s in changed
            ],
            positions=positions,
            removed=removed,
        )
        changed_ids = [s.id for s in changed]
        # A targeted section that came out unchanged gets no new version, but its status is
        # still written: the API marks it `drafting` when it accepts the request (RP-21), and
        # it must not stay that way.
        for s in assembly.sections:
            if s.id in targeted and s.id not in changed_ids:
                await reports.set_section_status(session, user_id, report_id, s.id, s.status)
        if report.kb_ingested and changed_ids:
            # Same transaction: the chatbot never sees new sections with old chunks, and a
            # failed re-ingest rolls the whole assembly back.
            await ingest_report(
                session, report_id, changed_ids, embedder=configurable.get("embedder")
            )

    logger.info(
        "assembled report_id=%s changed=%d removed=%d labels=%d",
        report_id,
        len(changed_ids),
        len(removed),
        len(assembly.labels),
    )
    return {}
