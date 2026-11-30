"""Analysis API (RP-37): run the analysis graph (RP-36) on a report and read its latest result.

`POST /api/reports/{id}/analysis` accepts work like the reports API (RP-21, see its module
docstring), in one transaction:

1. lock the user's report row, so it can't be deleted or change state meanwhile;
2. state guard: the report must be `awaiting_feedback` or `done` (written, not being revised),
   otherwise 409;
3. at least one completed section (the analysis graph's own rule, `is_completed`), otherwise
   409: the job would only fail with "nothing to analyse";
4. quotas, before any work: one of the user's `ANALYSES_PER_DAY` and the global LLM budget
   (429 with `reset_at`);
5. enqueue `run_analysis` under the report's fixed job id (`analysis_job_id`): if one is queued
   or running already, arq refuses it and the request is a 409; if Redis is down, a 503. Either
   way everything rolls back, quota use included;
6. commit.

The report's status doesn't change. The worker stores the result and sends the `analysis` event
(`{status: "done", analysis_id}` or `{status: "failed", message}`, RP-20). The job keeps no
result, so the id is free again once it ends (a re-run can be queued). Known gap: a job that dies
on its last try (worker shut down `MAX_TRIES` times mid-run) has its failure kept by arq for the
worker's `keep_result` (an hour), and new requests get the 409 until then.

`GET /api/reports/{id}/analysis` returns the newest analysis with `stale` (the report changed
since it ran, by RP-36's `report_hash`), or null if the report was never analysed.

Ownership (Contract 3): an unknown report or another user's is a 404 on both.
"""

import uuid

from fastapi import APIRouter, HTTPException, Request, Response

from app import quota
from app.agents.analysis import store
from app.api.accept import (
    CONFLICT,
    NOT_FOUND,
    UNAVAILABLE,
    UserId,
    app_settings,
    enqueue,
    locked_report,
    transaction,
)
from app.db.models import ReportStatus
from app.schemas.analysis import Analysis
from app.worker.queue import RUN_ANALYSIS, analysis_job_id

router = APIRouter(tags=["analysis"])

ANALYSABLE = frozenset({ReportStatus.awaiting_feedback, ReportStatus.done})
NOT_ANALYSABLE = "The report can be analysed once it is written and not being revised."
NOTHING_TO_ANALYSE = "The report has no completed section to analyse yet."
ALREADY_RUNNING = "An analysis of this report is already running."


@router.post(
    "/api/reports/{report_id}/analysis",
    status_code=202,
    response_class=Response,
    responses={**NOT_FOUND, **CONFLICT, **UNAVAILABLE},
)
async def start_analysis(report_id: uuid.UUID, request: Request, user_id: UserId) -> Response:
    """Analyse the report (sentiment and recommendations). Counts one of today's analyses."""
    settings = app_settings(request)
    async with transaction(request) as session:
        report = await locked_report(session, user_id, report_id)
        if report.status not in ANALYSABLE:
            raise HTTPException(409, NOT_ANALYSABLE)
        snapshot = await store.load_snapshot(session, user_id, report.id)
        if not snapshot.analysed:
            raise HTTPException(409, NOTHING_TO_ANALYSE)
        await quota.consume(session, user_id, "analyses", settings=settings)
        await quota.check_llm_budget(session, settings=settings)
        job_id = analysis_job_id(report.id)
        if not await enqueue(request, RUN_ANALYSIS, str(report.id), str(user_id), job_id=job_id):
            raise HTTPException(409, ALREADY_RUNNING)  # rolls the quota use back
    return Response(status_code=202)


@router.get(
    "/api/reports/{report_id}/analysis", response_model=Analysis | None, responses={**NOT_FOUND}
)
async def get_analysis(report_id: uuid.UUID, request: Request, user_id: UserId) -> Analysis | None:
    """The report's newest analysis and whether it is stale; null if it was never analysed."""
    async with request.app.state.sessionmaker() as session:
        # One snapshot, so the hash and the analysis can't straddle an edit committing meanwhile.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        latest = await store.latest_analysis(session, user_id, report_id)
    if latest is None:
        return None
    row = latest.analysis
    return Analysis.model_validate(
        {**row.result, "id": row.id, "created_at": row.created_at, "stale": latest.stale}
    )
