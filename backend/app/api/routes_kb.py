"""Knowledge-base ingest (RP-56, T39): put a report into the chat's knowledge base.

`POST /api/reports/{id}/kb` accepts work like the reports and analysis APIs (RP-21, RP-37), in
one transaction:

1. lock the user's report row;
2. state guard: the report must be `awaiting_feedback` or `done` (written, not being revised),
   otherwise 409;
3. enqueue `ingest_report` under the report's fixed job id (`ingest_job_id`): if one is queued or
   running already, arq refuses it and the request is a 409; if Redis is down, a 503;
4. commit.

No LLM is called (fastembed embeddings run locally), so there's no quota or LLM budget check.

The worker chunks and embeds every section, replaces the report's `kb_chunks` and sets
`kb_ingested` (`app.kb.ingest`), then sends the `kb` event (`{status: "done", chunks}` or
`{status: "failed", message}`, RP-20). The web chat gates on `kb_ingested` turning true
(`web/src/components/ChatWindow.tsx`).

Ownership (Contract 3): an unknown report or another user's is a 404.
"""

import uuid

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.accept import (
    CONFLICT,
    NOT_FOUND,
    UNAVAILABLE,
    UserId,
    enqueue,
    locked_report,
    transaction,
)
from app.db.models import ReportStatus
from app.worker.queue import INGEST_REPORT, ingest_job_id

router = APIRouter(tags=["kb"])

INGESTABLE = frozenset({ReportStatus.awaiting_feedback, ReportStatus.done})
NOT_INGESTABLE = (
    "The report can be added to the knowledge base once it is written and not being revised."
)
ALREADY_RUNNING = "The report is already being added to the knowledge base."


@router.post(
    "/api/reports/{report_id}/kb",
    status_code=202,
    response_class=Response,
    responses={**NOT_FOUND, **CONFLICT, **UNAVAILABLE},
)
async def start_ingest(report_id: uuid.UUID, request: Request, user_id: UserId) -> Response:
    """Prepare the report for chat questions."""
    async with transaction(request) as session:
        report = await locked_report(session, user_id, report_id)
        if report.status not in INGESTABLE:
            raise HTTPException(409, NOT_INGESTABLE)
        job_id = ingest_job_id(report.id)
        if not await enqueue(request, INGEST_REPORT, str(report.id), str(user_id), job_id=job_id):
            raise HTTPException(409, ALREADY_RUNNING)
    return Response(status_code=202)
