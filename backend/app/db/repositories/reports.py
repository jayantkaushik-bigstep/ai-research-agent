"""Report persistence: the assemble node (RP-14) and the worker's run bookkeeping (RP-20).

The assemble node calls `lock_report` … `save_assembly` inside **one transaction**: lock the
report, read its current sources and sections, then write sources, sections, section versions,
section-source links and claims. Anything that fails rolls the whole write back, so the previous
version stays intact.

The worker reads the report (`get_report`), moves its status (`set_status`), and holds
`try_lock_run` for a whole job so two jobs never drive one report's graph at the same time.

The reports API (RP-21) creates, lists, reads and deletes reports (`create_report`,
`list_reports`, the `report_*` readers, `delete_report`) and marks a section `drafting` when a
change request for it is accepted (`set_section_status`).

Every entry point on user data takes `user_id` and only touches a report that user owns
(Contract 3).
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    ChatSession,
    Claim,
    ClaimVerdict,
    PipelineVersion,
    Report,
    ReportStatus,
    Section,
    SectionSource,
    SectionStatus,
    SectionVersion,
    Source,
)


@dataclass(frozen=True)
class CurrentSection:
    id: uuid.UUID
    position: int
    title: str
    content: str
    version: int


@dataclass(frozen=True)
class SourceRow:
    url: str
    domain: str
    title: str | None
    label: str | None


@dataclass(frozen=True)
class ClaimRow:
    sentence: str
    source_url: str
    verdict: ClaimVerdict
    note: str | None = None


@dataclass(frozen=True)
class SectionRow:
    """A section whose content changed: it gets a new version, links and claims."""

    id: uuid.UUID
    position: int
    title: str
    subtopics: list[str]
    content: str
    version: int
    status: SectionStatus
    change_request: str | None
    source_urls: list[str] = field(default_factory=list)
    claims: list[ClaimRow] = field(default_factory=list)


@dataclass(frozen=True)
class ClaimView:
    """A claim of a section's current version, with its source's label."""

    id: uuid.UUID
    section_id: uuid.UUID
    sentence: str
    source_label: str
    verdict: ClaimVerdict
    note: str | None


async def create_report(
    session: AsyncSession, user_id: uuid.UUID, topic: str, pipeline_version: PipelineVersion
) -> Report:
    """Insert a `queued` report for the user; its checkpoint thread is its own id. The caller
    commits."""
    report_id = uuid.uuid4()
    stmt = (
        insert(Report)
        .values(
            id=report_id,
            user_id=user_id,
            topic=topic,
            thread_id=report_id.hex,
            pipeline_version=pipeline_version,
            status=ReportStatus.queued,
        )
        .returning(Report)
    )
    return (await session.execute(stmt)).scalar_one()


async def list_reports(session: AsyncSession, user_id: uuid.UUID) -> list[Report]:
    """The user's reports, newest first."""
    stmt = (
        select(Report)
        .where(Report.user_id == user_id)
        .order_by(Report.created_at.desc(), Report.id)
    )
    return list((await session.scalars(stmt)).all())


async def delete_report(session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID) -> bool:
    """Delete the user's report; its sections, versions, sources, claims, analyses, `kb_chunks`,
    chats and run events go with it (ON DELETE CASCADE). LangGraph checkpoint threads are not
    rows of these tables: the caller deletes them (`chat_thread_ids` lists the chats' threads).
    Returns False if the report isn't theirs. The caller commits."""
    stmt = (
        delete(Report).where(Report.id == report_id, Report.user_id == user_id).returning(Report.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def chat_thread_ids(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> list[str]:
    """Checkpoint threads of the user's chat sessions about the report."""
    stmt = select(ChatSession.thread_id).where(
        ChatSession.report_id == report_id, ChatSession.user_id == user_id
    )
    return list((await session.scalars(stmt)).all())


async def report_sections(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> list[Section]:
    """The user's report's sections in outline order (empty for another user's report)."""
    stmt = (
        select(Section)
        .join(Report, Report.id == Section.report_id)
        .where(Section.report_id == report_id, Report.user_id == user_id)
        .order_by(Section.position)
    )
    return list((await session.scalars(stmt)).all())


def _by_label() -> tuple[Any, Any]:
    # Labels are `S<n>`: shorter first, then by text, sorts S2 before S10.
    return func.length(Source.label), Source.label


async def report_sources(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> list[Source]:
    """The report's labelled sources (only fetched, cited pages get a label), by label number."""
    stmt = (
        select(Source)
        .join(Report, Report.id == Source.report_id)
        .where(
            Source.report_id == report_id,
            Report.user_id == user_id,
            Source.label.is_not(None),
        )
        .order_by(*_by_label())
    )
    return list((await session.scalars(stmt)).all())


async def report_section_labels(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> dict[uuid.UUID, list[str]]:
    """section id → labels of the sources it cites (`section_sources`), by label number."""
    stmt = (
        select(SectionSource.section_id, Source.label)
        .join(Source, Source.id == SectionSource.source_id)
        .join(Report, Report.id == Source.report_id)
        .where(
            Source.report_id == report_id,
            Report.user_id == user_id,
            Source.label.is_not(None),
        )
        .order_by(SectionSource.section_id, *_by_label())
    )
    labels: dict[uuid.UUID, list[str]] = {}
    for section_id, label in await session.execute(stmt):
        labels.setdefault(section_id, []).append(label)
    return labels


async def report_claims(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> list[ClaimView]:
    """Claims of each section's current version, in the order their sentences appear."""
    stmt = (
        select(
            Claim.id,
            Claim.section_id,
            Claim.sentence,
            Source.label,
            Claim.verdict,
            Claim.note,
        )
        .join(Section, Section.id == Claim.section_id)
        .join(Source, Source.id == Claim.source_id)
        .join(Report, Report.id == Section.report_id)
        .where(
            Section.report_id == report_id,
            Report.user_id == user_id,
            Claim.section_version == Section.version,
            Source.label.is_not(None),
        )
        .order_by(Section.position, func.strpos(Section.content, Claim.sentence), Claim.id)
    )
    return [ClaimView(*row) for row in await session.execute(stmt)]


async def section_versions(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID, section_id: uuid.UUID
) -> list[SectionVersion] | None:
    """The section's versions, oldest first; None if it isn't a section of the user's report."""
    owned = await session.scalar(
        select(Section.id)
        .join(Report, Report.id == Section.report_id)
        .where(Section.id == section_id, Section.report_id == report_id, Report.user_id == user_id)
    )
    if owned is None:
        return None
    stmt = (
        select(SectionVersion)
        .where(SectionVersion.section_id == section_id)
        .order_by(SectionVersion.version)
    )
    return list((await session.scalars(stmt)).all())


async def set_section_status(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    section_id: uuid.UUID,
    status: SectionStatus,
) -> bool:
    """Set the status of a section of the user's report. False if it isn't one. The caller
    commits."""
    owned = select(Report.id).where(Report.id == report_id, Report.user_id == user_id)
    stmt = (
        update(Section)
        .where(
            Section.id == section_id,
            Section.report_id == report_id,
            Section.report_id.in_(owned.scalar_subquery()),
        )
        .values(status=status)
        .returning(Section.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def get_report(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> Report | None:
    """The user's report, or None if it doesn't exist or isn't theirs."""
    stmt = select(Report).where(Report.id == report_id, Report.user_id == user_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def set_status(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    status: ReportStatus,
    *,
    error: str | None = None,
) -> bool:
    """Set the status (and `error`, cleared unless given) of the user's report; bumps
    `updated_at`. Returns False if the report isn't theirs. The caller commits."""
    stmt = (
        update(Report)
        .where(Report.id == report_id, Report.user_id == user_id)
        .values(status=status, error=error)
        .returning(Report.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def has_sections(session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID) -> bool:
    """True once the user's report has been assembled at least once."""
    stmt = select(
        exists().where(
            Section.report_id == report_id,
            Section.report_id == Report.id,
            Report.user_id == user_id,
        )
    )
    return bool(await session.scalar(stmt))


async def try_lock_run(session: AsyncSession, report_id: uuid.UUID) -> bool:
    """Try to take the report's run lock; held until this session's transaction ends (or its
    connection drops, so a crashed worker can't leave it held). False if another job holds it."""
    # The single 64-bit key space, separate from run_events' two-key locks. 64 bits of a random
    # UUID, so two reports practically never share a lock.
    key = int.from_bytes(report_id.bytes[:8], "big", signed=True)
    return bool(await session.scalar(select(func.pg_try_advisory_xact_lock(key))))


async def lock_report(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> Report | None:
    """The user's report, row-locked until the transaction ends; None if it isn't theirs.

    The lock serializes concurrent assembles of one report, so two runs can't hand out the
    same new source label.
    """
    stmt = select(Report).where(Report.id == report_id, Report.user_id == user_id).with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


async def source_labels(session: AsyncSession, report_id: uuid.UUID) -> dict[str, str | None]:
    """url → label (None for a stored source that was never cited) for a locked report."""
    rows = await session.execute(
        select(Source.url, Source.label).where(Source.report_id == report_id)
    )
    return {url: label for url, label in rows}


async def current_sections(
    session: AsyncSession, report_id: uuid.UUID
) -> dict[uuid.UUID, CurrentSection]:
    rows = await session.execute(
        select(Section.id, Section.position, Section.title, Section.content, Section.version).where(
            Section.report_id == report_id
        )
    )
    return {row.id: CurrentSection(*row) for row in rows}


async def save_assembly(
    session: AsyncSession,
    report_id: uuid.UUID,
    *,
    sources: list[SourceRow],
    changed: list[SectionRow],
    positions: dict[uuid.UUID, int],
    removed: list[uuid.UUID],
) -> None:
    """Write one assembly of a locked report. The caller owns (and commits) the transaction.

    - Sources are inserted once per URL. A label, once set, is never changed or cleared.
    - `removed` sections are deleted (their versions, links and claims cascade).
    - Unchanged sections only get their `positions` updated; their content isn't touched.
    - Each `changed` section is upserted at its new version, with a `section_versions` row, its
      source links replaced and its claims added for that version.
    """
    source_ids = await _upsert_sources(session, report_id, sources)

    if removed:
        await session.execute(
            delete(Section).where(Section.report_id == report_id, Section.id.in_(removed))
        )
    for section_id, position in positions.items():
        await session.execute(
            update(Section)
            .where(Section.report_id == report_id, Section.id == section_id)
            .values(position=position)
        )

    for row in changed:
        values = {
            "title": row.title,
            "subtopics": row.subtopics,
            "content": row.content,
            "version": row.version,
            "status": row.status,
            "position": row.position,
        }
        await session.execute(
            insert(Section)
            .values(id=row.id, report_id=report_id, **values)
            .on_conflict_do_update(
                index_elements=[Section.id],
                set_=values,
                # An id that belongs to another report is never overwritten.
                where=Section.report_id == report_id,
            )
        )
        await session.execute(
            insert(SectionVersion).values(
                section_id=row.id,
                version=row.version,
                content=row.content,
                change_request=row.change_request,
            )
        )
        await session.execute(delete(SectionSource).where(SectionSource.section_id == row.id))
        if row.source_urls:
            await session.execute(
                insert(SectionSource),
                [{"section_id": row.id, "source_id": source_ids[u]} for u in row.source_urls],
            )
        if row.claims:
            await session.execute(
                insert(Claim),
                [
                    {
                        "section_id": row.id,
                        "section_version": row.version,
                        "sentence": c.sentence,
                        "source_id": source_ids[c.source_url],
                        "verdict": c.verdict,
                        "note": c.note,
                    }
                    for c in row.claims
                ],
            )


async def _upsert_sources(
    session: AsyncSession, report_id: uuid.UUID, sources: list[SourceRow]
) -> dict[str, uuid.UUID]:
    for source in sources:
        stmt = insert(Source).values(
            report_id=report_id,
            url=source.url,
            domain=source.domain,
            title=source.title,
            label=source.label,
            fetched_ok=True,  # only fetched pages ever reach the research state
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[Source.report_id, Source.url],
                # Keep an existing label; give one only to a source that had none.
                set_={"label": func.coalesce(Source.label, stmt.excluded.label)},
            )
        )
    rows = await session.execute(select(Source.url, Source.id).where(Source.report_id == report_id))
    return {url: source_id for url, source_id in rows}
