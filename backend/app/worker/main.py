"""arq worker (RP-20): `arq app.worker.main.WorkerSettings` (`make dev-worker`).

- `max_jobs=2`: at most two graph runs at a time per worker, which also keeps free-tier LLM
  rate limits in reach (ADR 0003). `job_timeout=900` s; runs stop a minute earlier themselves
  (`jobs.RUN_TIMEOUT_S`) so a timeout is recorded as a failed run.
- Startup opens what the API opens (`app.main`): the database engine and sessions, the LangGraph
  Postgres checkpointer (creating its tables), a Redis client and the run event bus, and turns
  tracing on or off. The compiled research and analysis graphs live in the job context.
  Shutdown closes them.
- `WorkerSettings` is built when arq looks it up, not at import, so importing this module (tests)
  doesn't read settings.
- arq logs each job's arguments when it starts. Resume values carry the user's own text (outline
  edits, feedback), so that line is logged without them (security rules: no user content in logs).
"""

import logging
from contextlib import AsyncExitStack
from typing import Any

import redis.asyncio as aioredis
from arq.connections import RedisSettings
from arq.worker import func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.analysis.graph import build_analysis_graph
from app.agents.research.graph import build_graph, checkpoint_serde
from app.config import Settings, get_settings
from app.db.session import open_checkpointer
from app.events.bus import EventBus
from app.logs import configure_logging
from app.observability import configure_tracing
from app.worker import jobs

logger = logging.getLogger(__name__)

MAX_JOBS = 2
FUNCTIONS = [
    jobs.start_report,
    jobs.resume_report,
    # No result kept: the API enqueues it under a fixed id per report (`analysis_job_id`), which
    # must be free again once the job ends, so a re-run can be queued (RP-37).
    func(jobs.run_analysis, keep_result=0),
    # Same reasoning, under `ingest_job_id` (RP-56).
    func(jobs.ingest_report, keep_result=0),
]
_REDIS_TIMEOUT_S = 1.0
# arq's "job started" line: `<elapsed>s → <job_id>:<function>(<args>)<extra>`.
_JOB_START_FORMAT = "%6.2fs → %s(%s)%s"


class RedactJobArgs(logging.Filter):
    """Drops the arguments from arq's "job started" log line; ids are in the job id anyway."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg == _JOB_START_FORMAT and isinstance(record.args, tuple):
            args = list(record.args)
            if len(args) == 4:
                args[2] = "…"
                record.args = tuple(args)
        return True


def _configure_logs() -> None:
    configure_logging()
    arq_logger = logging.getLogger("arq")
    arq_logger.handlers = []  # arq's CLI adds a plain-text handler; use the JSON one on root
    arq_logger.propagate = True
    worker_logger = logging.getLogger("arq.worker")
    if not any(isinstance(f, RedactJobArgs) for f in worker_logger.filters):
        worker_logger.addFilter(RedactJobArgs())


async def startup(ctx: dict[str, Any]) -> None:
    _configure_logs()
    settings: Settings = ctx.setdefault("settings", get_settings())
    configure_tracing(settings)
    stack = AsyncExitStack()
    ctx["exit_stack"] = stack
    try:
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        stack.push_async_callback(engine.dispose)
        redis = aioredis.Redis.from_url(
            settings.redis_url,
            socket_timeout=_REDIS_TIMEOUT_S,
            socket_connect_timeout=_REDIS_TIMEOUT_S,
        )
        stack.push_async_callback(redis.aclose)
        checkpointer = await stack.enter_async_context(
            open_checkpointer(settings.database_url, serde=checkpoint_serde())
        )
    except BaseException:
        await stack.aclose()
        raise
    sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
    ctx.update(
        sessionmaker=sessionmaker,
        events=EventBus(sessionmaker, redis),
        checkpointer=checkpointer,
        research_graph=build_graph(checkpointer),
        analysis_graph=build_analysis_graph(sessionmaker),
    )
    logger.info("Worker started", extra={"env": settings.env})


async def shutdown(ctx: dict[str, Any]) -> None:
    stack: AsyncExitStack | None = ctx.pop("exit_stack", None)
    if stack is not None:
        await stack.aclose()


def worker_settings(settings: Settings | None = None) -> dict[str, Any]:
    """The arq worker options (a dict is a valid arq `WorkerSettings`)."""
    s = settings or get_settings()
    return {
        "functions": FUNCTIONS,
        "on_startup": startup,
        "on_shutdown": shutdown,
        "redis_settings": RedisSettings.from_dsn(s.redis_url),
        "max_jobs": MAX_JOBS,
        "job_timeout": jobs.JOB_TIMEOUT_S,
        "max_tries": jobs.MAX_TRIES,
        "ctx": {"settings": s},
    }


def __getattr__(name: str) -> Any:
    # arq's CLI looks up `app.worker.main.WorkerSettings`; build it then, not at import.
    if name == "WorkerSettings":
        return worker_settings()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
