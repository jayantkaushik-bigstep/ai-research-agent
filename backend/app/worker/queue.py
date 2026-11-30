"""Enqueueing worker jobs (RP-21): how the API hands work to the arq worker (`app.worker.jobs`).

Jobs are enqueued by name with ids as strings, as the worker's functions expect. This module
imports nothing from the jobs or the graphs, so the API can use it without loading them.
"""

from typing import Any

from arq.connections import ArqRedis

START_REPORT = "start_report"
RESUME_REPORT = "resume_report"


class ArqJobQueue:
    """The arq queue on the app's Redis. Redis errors (and timeouts) propagate to the caller,
    which rolls back the request's transaction."""

    def __init__(self, redis: ArqRedis) -> None:
        self.redis = redis

    async def enqueue(self, function: str, *args: Any, job_id: str | None = None) -> None:
        """Enqueue `function(*args)`. Raises if the job could not be queued."""
        # arq returns None when a job with this id is queued already: nothing more to do.
        await self.redis.enqueue_job(function, *args, _job_id=job_id)
