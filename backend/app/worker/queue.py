"""Enqueueing worker jobs (RP-21): how the API hands work to the arq worker (`app.worker.jobs`).

Jobs are enqueued by name with ids as strings, as the worker's functions expect. This module
imports nothing from the jobs or the graphs, so the API can use it without loading them.
"""

from typing import Any

from arq.connections import ArqRedis

START_REPORT = "start_report"
RESUME_REPORT = "resume_report"
RUN_ANALYSIS = "run_analysis"
INGEST_REPORT = "ingest_report"


def analysis_job_id(report_id: object) -> str:
    """One analysis job per report at a time: arq refuses a second job with this id while one is
    queued or running. `run_analysis` keeps no result (`keep_result=0`, `app.worker.main`), so
    the id is free again as soon as the job ends."""
    return f"analysis:{report_id}"


def ingest_job_id(report_id: object) -> str:
    """One ingest job per report at a time, same reasoning as `analysis_job_id`."""
    return f"ingest:{report_id}"


class ArqJobQueue:
    """The arq queue on the app's Redis. Redis errors (and timeouts) propagate to the caller,
    which rolls back the request's transaction."""

    def __init__(self, redis: ArqRedis) -> None:
        self.redis = redis

    async def enqueue(self, function: str, *args: Any, job_id: str | None = None) -> bool:
        """Enqueue `function(*args)`. False when a job with `job_id` is queued or running already
        (or its result is still kept); raises if the job could not be queued."""
        return await self.redis.enqueue_job(function, *args, _job_id=job_id) is not None
