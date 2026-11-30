"""Accepting work (RP-21, shared with RP-37): the helpers every route that hands a job to the
worker uses. The pattern itself is described in `app/api/routes_reports.py`: lock the report row,
state guard (409), quotas (429), enqueue (503 and a rollback if Redis refuses), commit.
"""

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import Report
from app.db.repositories import reports
from app.deps import current_user_id
from app.quota import ReportNotFound
from app.schemas.system import ErrorBody

logger = logging.getLogger(__name__)

UserId = Annotated[uuid.UUID, Depends(current_user_id)]

QUEUE_UNAVAILABLE = "The job queue is unavailable. Try again shortly."

NOT_FOUND = {404: {"model": ErrorBody, "description": "Unknown report (or another user's)"}}
CONFLICT = {409: {"model": ErrorBody, "description": "The report is in the wrong state"}}
UNAVAILABLE = {503: {"model": ErrorBody, "description": "The job queue is unavailable"}}
# 429 is documented app-wide (QuotaErrorBody).


def app_settings(request: Request) -> Settings:
    return request.app.state.settings


@asynccontextmanager
async def transaction(request: Request) -> AsyncIterator[AsyncSession]:
    """One transaction: committed when the block ends, rolled back if it raises."""
    async with request.app.state.sessionmaker() as session, session.begin():
        yield session


async def locked_report(session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID) -> Report:
    """The user's report, row-locked until the transaction ends; 404 if it isn't theirs."""
    report = await reports.lock_report(session, user_id, report_id)
    if report is None:
        raise ReportNotFound(report_id)
    return report


async def enqueue(request: Request, function: str, *args: Any, job_id: str | None = None) -> bool:
    """Enqueue a worker job. False when a job with `job_id` is already queued or running; a
    Redis failure is a 503 (the caller's transaction rolls back)."""
    try:
        return await request.app.state.jobs.enqueue(function, *args, job_id=job_id)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Job not enqueued function=%s (%s)", function, type(exc).__name__)
        raise HTTPException(503, QUEUE_UNAVAILABLE) from None
