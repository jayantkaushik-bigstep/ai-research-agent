"""Reports API (RP-21): create, list, read and delete reports, and answer the research graph's
pauses (outline approval, feedback, finalize) or retry a failed run.

**Accepting work (ADR 0003).** No request runs the graph: each one checks and records what it
can in one transaction, enqueues a worker job and returns. In order:

1. lock the user's report row (`FOR UPDATE`), so two requests for one report take turns;
2. state guard: the report must be in the status the action answers, otherwise 409;
3. quotas, counted before any work (`app.quota`): 429 with `reset_at` when one is used up;
4. the busy status the action leads to (`researching` for an outline, `revising` and the target
   section `drafting` for feedback), so the next refetch shows it and a second click gets a 409
   at once (critical-patterns, "UI unlocked between accepted and picked up");
5. enqueue the job; if Redis refuses it, the transaction rolls back, quota use included, and the
   request is a 503;
6. commit.

A new report also holds the worker's run lock (`reports.try_lock_run`) until it commits: a
worker that picks the job up before the row is visible defers it instead of dropping it.

Each accepted outline, feedback, finalize or retry gets a fresh `resume_key`, so the worker
applies it at most once (RP-20). A repeated outline approval or feedback request is refused by
the state guard (the first one moved the report on), and enqueues nothing.

Known gaps, both rare: if the commit fails after the job was enqueued, the job still runs (the
client saw a 500, and no quota was counted). And a finalize keeps `awaiting_feedback` until the
worker runs it (the RP-20/RP-29 contract), so a feedback request from another tab in that window
is accepted; the worker finalizes first and ignores it (a lost round, a section left `drafting`
on a `done` report).

**Ownership (Contract 3).** Every query filters by the current user; an unknown report, another
user's report, or a section of neither, is a 404.

**Deletes are real.** `DELETE` removes the report's rows (sections, sources, claims, analyses,
`kb_chunks`, chats and run events cascade) and the LangGraph checkpoint threads of the report and
its chats. A report whose job is running right now (the worker holds its run lock), or one of
whose chats is answering a question (RP-42), is a 409: deleting under a running graph would leave
it writing checkpoints for a report that is gone.
"""

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app import quota
from app.agents.research import state as research
from app.api.routes_chat import answering
from app.config import Settings
from app.db.models import PipelineVersion, Report, ReportStatus, SectionStatus
from app.db.repositories import chats, reports, users
from app.deps import LOCAL_USER_EMAIL, LOCAL_USER_ID, LOCAL_USER_PASSWORD_HASH, current_user_id
from app.quota import ReportNotFound
from app.schemas.reports import (
    Feedback,
    NewReport,
    Outline,
    OutlineSection,
    Quota,
    ReportClaim,
    ReportDetail,
    ReportSection,
    ReportSource,
    ReportSummary,
    SectionVersion,
)
from app.schemas.system import ErrorBody
from app.worker.queue import RESUME_REPORT, START_REPORT

logger = logging.getLogger(__name__)

router = APIRouter(tags=["reports"])

UserId = Annotated[uuid.UUID, Depends(current_user_id)]

QUEUE_UNAVAILABLE = "The job queue is unavailable. Try again shortly."
BUSY = "The report is busy with another change."
WRONG_STATE = {
    "outline": "The report isn't waiting for an outline approval.",
    "feedback": "The report isn't waiting for feedback.",
    "retry": "Only a failed report can be retried.",
}

_404 = {404: {"model": ErrorBody, "description": "Unknown report (or another user's)"}}
_409 = {409: {"model": ErrorBody, "description": "The report is in the wrong state"}}
_503 = {503: {"model": ErrorBody, "description": "The job queue is unavailable"}}
# 429 is documented app-wide (QuotaErrorBody).


# ---------------------------------------------------------------- helpers


def _settings(request: Request) -> Settings:
    return request.app.state.settings


@asynccontextmanager
async def _transaction(request: Request) -> AsyncIterator[AsyncSession]:
    """One transaction: committed when the block ends, rolled back if it raises."""
    async with request.app.state.sessionmaker() as session, session.begin():
        yield session


async def _locked(session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID) -> Report:
    report = await reports.lock_report(session, user_id, report_id)
    if report is None:
        raise ReportNotFound(report_id)
    return report


def _guard(report: Report, allowed: ReportStatus, action: str) -> None:
    if report.status != allowed:
        raise HTTPException(409, WRONG_STATE[action])


async def _enqueue(request: Request, function: str, *args: Any, job_id: str | None = None) -> None:
    """Enqueue a worker job; a Redis failure is a 503 (the caller's transaction rolls back)."""
    try:
        await request.app.state.jobs.enqueue(function, *args, job_id=job_id)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Job not enqueued function=%s (%s)", function, type(exc).__name__)
        raise HTTPException(503, QUEUE_UNAVAILABLE) from None


async def _resume(request: Request, report: Report, pause: str | None, value: Any = None) -> None:
    """Enqueue `resume_report` with a fresh idempotency key (RP-20)."""
    key = uuid.uuid4().hex
    await _enqueue(
        request,
        RESUME_REPORT,
        str(report.id),
        str(report.user_id),
        key,
        pause,
        value,
        job_id=f"resume:{report.id}:{key}",
    )


async def _paused_values(request: Request, report: Report) -> dict[str, Any]:
    """The research state saved at the pause the report waits at (empty otherwise)."""
    if report.status not in (ReportStatus.awaiting_outline, ReportStatus.awaiting_feedback):
        return {}
    config = {"configurable": {"thread_id": report.thread_id}}
    saved = await request.app.state.checkpointer.aget_tuple(config)
    return saved.checkpoint["channel_values"] if saved is not None else {}


def _outline_out(outline: research.Outline) -> Outline:
    # Built without validation: it's the graph's own outline, shown as it is.
    return Outline.model_construct(
        sections=[
            OutlineSection.model_construct(
                id=uuid.UUID(hex=s.id), title=s.title, subtopics=s.subtopics, queries=s.queries
            )
            for s in outline.sections
        ]
    )


def _outline_in(outline: Outline, planned: set[str]) -> dict[str, Any]:
    """The graph's resume value. Section ids are the graph's form (hex): the feedback router
    matches them as text, and assemble turns them into the sections' row ids. Only an id of the
    planned outline is kept; any other section (added in the editor) gets a fresh id, so a
    client can never name a row id, such as another report's section."""

    def section_id(given: uuid.UUID | None) -> str:
        return given.hex if given is not None and given.hex in planned else uuid.uuid4().hex

    return research.Outline(
        sections=[
            research.OutlineSection(
                id=section_id(s.id),
                title=s.title,
                subtopics=s.subtopics,
                queries=s.queries,
            )
            for s in outline.sections
        ]
    ).model_dump()


# ---------------------------------------------------------------- reports


@router.post("/api/reports", status_code=201, response_model=ReportSummary, responses={**_503})
async def create_report(body: NewReport, request: Request, user_id: UserId) -> Report:
    """Start a report on a topic: counts against today's report quota, then queues the run."""
    settings = _settings(request)
    async with _transaction(request) as session:
        if user_id == LOCAL_USER_ID:  # accounts are descoped: the built-in user's row
            await users.ensure_user(session, user_id, LOCAL_USER_EMAIL, LOCAL_USER_PASSWORD_HASH)
        await quota.consume(session, user_id, "reports", settings=settings)
        await quota.check_llm_budget(session, settings=settings)
        report = await reports.create_report(
            session, user_id, body.topic, PipelineVersion(settings.pipeline_version)
        )
        await reports.try_lock_run(session, report.id)  # held until commit (module docstring)
        await _enqueue(request, START_REPORT, str(report.id), str(user_id))
    return report


@router.get("/api/reports", response_model=list[ReportSummary])
async def list_reports(request: Request, user_id: UserId) -> list[Report]:
    """The user's reports, newest first."""
    async with request.app.state.sessionmaker() as session:
        return await reports.list_reports(session, user_id)


@router.get("/api/reports/{report_id}", response_model=ReportDetail, responses={**_404})
async def get_report(report_id: uuid.UUID, request: Request, user_id: UserId) -> ReportDetail:
    """One report with its sections (current version, cited labels, claims) and sources."""
    async with request.app.state.sessionmaker() as session:
        # One snapshot, so an assemble committing meanwhile can't mix two versions.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        report = await reports.get_report(session, user_id, report_id)
        if report is None:
            raise ReportNotFound(report_id)
        sections = await reports.report_sections(session, user_id, report_id)
        labels = await reports.report_section_labels(session, user_id, report_id)
        claims = await reports.report_claims(session, user_id, report_id)
        sources = await reports.report_sources(session, user_id, report_id)

    values = await _paused_values(request, report)
    outline = values.get("outline") if report.status == ReportStatus.awaiting_outline else None
    clarification = (
        values.get("clarification") if report.status == ReportStatus.awaiting_feedback else None
    )
    claims_by_section: dict[uuid.UUID, list[ReportClaim]] = {}
    for c in claims:
        claims_by_section.setdefault(c.section_id, []).append(
            ReportClaim(
                id=c.id,
                sentence=c.sentence,
                source_label=c.source_label,
                verdict=c.verdict,
                note=c.note,
            )
        )
    return ReportDetail(
        id=report.id,
        topic=report.topic,
        status=report.status,
        created_at=report.created_at,
        updated_at=report.updated_at,
        kb_ingested=report.kb_ingested,
        sections=[
            ReportSection(
                id=s.id,
                position=s.position,
                title=s.title,
                content=s.content,
                version=s.version,
                status=s.status,
                source_labels=labels.get(s.id, []),
                claims=claims_by_section.get(s.id, []),
            )
            for s in sections
        ],
        sources=[
            ReportSource(id=s.id, label=s.label, url=s.url, domain=s.domain, title=s.title)
            for s in sources
            if s.label is not None
        ],
        clarification=clarification or None,
        outline=_outline_out(outline) if isinstance(outline, research.Outline) else None,
    )


@router.delete(
    "/api/reports/{report_id}", status_code=204, response_class=Response, responses={**_404, **_409}
)
async def delete_report(report_id: uuid.UUID, request: Request, user_id: UserId) -> Response:
    """Delete the report, everything stored under it and its checkpoint threads."""
    # The chats' answering locks are held until after the commit, like the run lock: no answer
    # still running writes a checkpoint after its thread is deleted, and none starts meanwhile.
    async with AsyncExitStack() as chat_locks, _transaction(request) as session:
        report = await _locked(session, user_id, report_id)
        # Held until commit, so no job starts driving the graph while it's being deleted.
        if not await reports.try_lock_run(session, report.id):
            raise HTTPException(409, BUSY)
        threads = [report.thread_id]
        for chat in await chats.report_chats(session, user_id, report.id):
            await chat_locks.enter_async_context(answering(request, chat.id))
            threads.append(chat.thread_id)
        await reports.delete_report(session, user_id, report.id)
        # Before the commit: if this fails, the rows are kept and the delete can be retried.
        for thread_id in threads:
            await request.app.state.checkpointer.adelete_thread(thread_id)
    return Response(status_code=204)


@router.get(
    "/api/reports/{report_id}/sections/{section_id}/versions",
    response_model=list[SectionVersion],
    responses={**_404},
)
async def section_versions(
    report_id: uuid.UUID, section_id: uuid.UUID, request: Request, user_id: UserId
) -> list[Any]:
    """A section's history, oldest first."""
    async with request.app.state.sessionmaker() as session:
        versions = await reports.section_versions(session, user_id, report_id, section_id)
    if versions is None:
        raise ReportNotFound(report_id)
    return versions


# ---------------------------------------------------------------- answering the pauses


@router.post(
    "/api/reports/{report_id}/outline",
    status_code=202,
    response_class=Response,
    responses={**_404, **_409, **_503},
)
async def approve_outline(
    report_id: uuid.UUID, body: Outline, request: Request, user_id: UserId
) -> Response:
    """Approve the outline, as edited; research starts on it."""
    async with _transaction(request) as session:
        report = await _locked(session, user_id, report_id)
        _guard(report, ReportStatus.awaiting_outline, "outline")
        planned = (await _paused_values(request, report)).get("outline")
        planned_ids = (
            {s.id for s in planned.sections} if isinstance(planned, research.Outline) else set()
        )
        value = _outline_in(body, planned_ids)
        await quota.check_llm_budget(session, settings=_settings(request))
        await reports.set_status(session, user_id, report.id, ReportStatus.researching)
        await _resume(request, report, "outline", value)
    return Response(status_code=202)


@router.post(
    "/api/reports/{report_id}/feedback",
    status_code=202,
    response_class=Response,
    responses={**_404, **_409, **_503},
)
async def send_feedback(
    report_id: uuid.UUID, body: Feedback, request: Request, user_id: UserId
) -> Response:
    """A change request for one section, or for the whole report (the worker's router picks the
    sections, or asks a question). Counts one of the report's feedback rounds."""
    settings = _settings(request)
    async with _transaction(request) as session:
        report = await _locked(session, user_id, report_id)
        _guard(report, ReportStatus.awaiting_feedback, "feedback")
        if body.section_id is not None and not await reports.set_section_status(
            session, user_id, report.id, body.section_id, SectionStatus.drafting
        ):
            raise ReportNotFound(report_id)  # not a section of this report
        await quota.consume_feedback_round(session, user_id, report.id, settings=settings)
        await quota.check_llm_budget(session, settings=settings)
        await reports.set_status(session, user_id, report.id, ReportStatus.revising)
        value: dict[str, str] = {"message": body.message}
        if body.section_id is not None:
            value["section_id"] = body.section_id.hex  # the outline's id form (see _outline_in)
        await _resume(request, report, "feedback", value)
    return Response(status_code=202)


@router.post(
    "/api/reports/{report_id}/finalize",
    status_code=202,
    response_class=Response,
    responses={**_404, **_409, **_503},
)
async def finalize_report(report_id: uuid.UUID, request: Request, user_id: UserId) -> Response:
    """Finish the report. It stays `awaiting_feedback` until the run ends and sets `done`
    (RP-20, RP-29)."""
    async with _transaction(request) as session:
        report = await _locked(session, user_id, report_id)
        _guard(report, ReportStatus.awaiting_feedback, "feedback")
        await _resume(request, report, "feedback", {"action": "done"})
    return Response(status_code=202)


@router.post(
    "/api/reports/{report_id}/retry",
    status_code=202,
    response_class=Response,
    responses={**_404, **_409, **_503},
)
async def retry_report(report_id: uuid.UUID, request: Request, user_id: UserId) -> Response:
    """Carry a failed run on from its last checkpoint. The report stays `failed` until the
    worker picks the job up (it only retries a failed report) and sets the running status."""
    async with _transaction(request) as session:
        report = await _locked(session, user_id, report_id)
        _guard(report, ReportStatus.failed, "retry")
        await quota.check_llm_budget(session, settings=_settings(request))
        await _resume(request, report, None)
    return Response(status_code=202)


# ---------------------------------------------------------------- quota


@router.get("/api/quota", response_model=Quota)
async def get_quota(request: Request, user_id: UserId) -> Quota:
    """Today's report quota (the dashboard shows what's left and when it resets)."""
    async with request.app.state.sessionmaker() as session:
        used, cap, reset_at = await quota.reports_today(
            session, user_id, settings=_settings(request)
        )
    return Quota(reports_used=used, reports_per_day=cap, reset_at=reset_at)
