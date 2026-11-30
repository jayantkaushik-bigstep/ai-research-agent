"""Database access for the analysis graph (RP-36): load a report snapshot, hash it, save and
read back analyses.

Storage assumptions (RP-14's assemble node and `app/db/repositories/reports.py` are not merged
yet; this module reads the existing tables directly, the same way `app/kb/ingest.py` does, and
should move onto RP-14's repository once it lands):
- `sections.content` is the section's markdown with inline `[n]` markers; `version` is bumped
  on every edit (history in `section_versions`).
- `sources.label` (`S1`...) is stable per report and set only on fetched sources.
- `section_sources` links a section to the sources it cites. Like the report view (RP-28), the
  analysis trusts that relation, not the `[n]` markers in the text ("Text-matched citation
  markers", critical-patterns.md), so a reference is valid only if it is in that relation.

Contract 3: `load_snapshot` and `latest_analysis` check the report belongs to `user_id`; an
unknown or foreign report raises `ReportNotFound` (the API maps it to 404).
"""

import hashlib
import json
import uuid
from dataclasses import dataclass

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.analysis.schemas import (
    AnalysisResult,
    ReportSnapshot,
    SectionSnapshot,
    SourceSnapshot,
    is_completed,
)
from app.db.models import Analysis, Report, Section, SectionSource, Source


class ReportNotFound(Exception):
    """No report with this id belongs to this user."""


async def load_snapshot(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> ReportSnapshot:
    """The report's sections (in order, with the labels each cites) and the labelled sources
    cited by its completed sections."""
    topic = await session.scalar(
        select(Report.topic).where(Report.id == report_id, Report.user_id == user_id)
    )
    if topic is None:
        raise ReportNotFound(str(report_id))

    rows = await session.execute(
        select(Section).where(Section.report_id == report_id).order_by(Section.position)
    )
    links = await session.execute(
        select(SectionSource.section_id, Source.label)
        .join(Source, Source.id == SectionSource.source_id)
        .join(Section, Section.id == SectionSource.section_id)
        .where(Section.report_id == report_id, Source.label.is_not(None))
    )
    labels: dict[uuid.UUID, set[str]] = {}
    for section_id, label in links:
        labels.setdefault(section_id, set()).add(label)

    sections = [
        SectionSnapshot(
            id=s.id,
            position=s.position,
            title=s.title,
            content=s.content,
            version=s.version,
            status=str(s.status),
            source_labels=sorted(labels.get(s.id, ()), key=_label_order),
        )
        for s in rows.scalars()
    ]
    cited = {label for s in sections if is_completed(s) for label in s.source_labels}
    sources = await session.execute(
        select(Source).where(Source.report_id == report_id, Source.label.in_(cited))
    )
    return ReportSnapshot(
        report_id=report_id,
        topic=topic,
        sections=sections,
        sources=sorted(
            (
                SourceSnapshot(
                    label=src.label or "",
                    url=src.url,
                    domain=src.domain,
                    title=src.title,
                    text=src.extracted_text,
                )
                for src in sources.scalars()
            ),
            key=lambda src: _label_order(src.label),
        ),
    )


def report_hash(snapshot: ReportSnapshot) -> str:
    """SHA-256 over everything the analysis depends on: every section's id, position, title,
    status, version, content and cited labels, plus each cited source's label and URL. Any
    section edit changes it, so a stored analysis whose hash differs is stale."""
    payload = {
        "sections": [
            [str(s.id), s.position, s.title, s.status, s.version, s.content, s.source_labels]
            for s in snapshot.sections
        ],
        "sources": [[s.label, s.url] for s in snapshot.sources],
    }
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def save_analysis(
    session: AsyncSession, report_id: uuid.UUID, hash_: str, result: AnalysisResult
) -> uuid.UUID:
    """Insert one `analyses` row and commit; returns its id. Older rows are kept (history)."""
    inserted = await session.execute(
        insert(Analysis)
        .values(report_id=report_id, report_hash=hash_, result=result.model_dump(mode="json"))
        .returning(Analysis.id)
    )
    analysis_id = inserted.scalar_one()
    await session.commit()
    return analysis_id


@dataclass(frozen=True)
class LatestAnalysis:
    analysis: Analysis
    stale: bool  # the report changed since this analysis ran


async def latest_analysis(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> LatestAnalysis | None:
    """The newest analysis of the report and whether it is stale (for T37's `GET`), or None if
    the report has never been analysed."""
    snapshot = await load_snapshot(session, user_id, report_id)  # ownership check first
    analysis = await session.scalar(
        select(Analysis)
        .where(Analysis.report_id == report_id)
        .order_by(Analysis.created_at.desc(), Analysis.id.desc())
        .limit(1)
    )
    if analysis is None:
        return None
    return LatestAnalysis(analysis=analysis, stale=analysis.report_hash != report_hash(snapshot))


def _label_order(label: str) -> tuple[int, str]:
    """S2 before S10."""
    digits = label[1:]
    return (int(digits), label) if digits.isdigit() else (0, label)
