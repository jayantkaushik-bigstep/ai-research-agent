"""Worker test fixtures: a started worker context on the test Postgres + Redis (RP-20)."""

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.db.models import PipelineVersion, Report, ReportStatus
from app.providers.embeddings import FakeEmbedder
from app.worker.main import shutdown, startup
from tests.db.conftest import sessions, user, users  # noqa: F401  (fixtures)


def worker_settings_for_tests(database_url: str, redis_url: str, **overrides: object) -> Settings:
    """Every value the worker reads, given explicitly (never a developer's `.env`)."""
    values: dict[str, object] = {
        "env": "test",
        "database_url": database_url,
        "redis_url": redis_url,
        "pipeline_version": "v2",
        "verify_enabled": True,
    }
    return Settings(_env_file=None, **(values | overrides))


@pytest.fixture
async def ctx(engine: object, database_url: str, redis_url: str) -> AsyncIterator[dict]:
    """The job context the worker's startup builds, with the fake embedder. Tests swap
    `research_graph` for a scripted graph on the same checkpointer."""
    context: dict = {"settings": worker_settings_for_tests(database_url, redis_url)}
    await startup(context)
    context["embedder"] = FakeEmbedder()
    threads: list[str] = []
    context["test_threads"] = threads
    yield context
    for thread_id in threads:
        await context["checkpointer"].adelete_thread(thread_id)
    await shutdown(context)


async def new_report(
    sessions: async_sessionmaker,  # noqa: F811
    user_id: uuid.UUID,
    threads: list[str] | None = None,
    status: ReportStatus = ReportStatus.queued,
) -> Report:
    """A committed report (removed with its user). Its checkpoint thread is noted for cleanup."""
    async with sessions() as s:
        report = await s.scalar(
            insert(Report)
            .values(
                user_id=user_id,
                topic="Battery swapping",
                thread_id=f"test-{uuid.uuid4().hex}",
                pipeline_version=PipelineVersion.v2,
                status=status,
            )
            .returning(Report)
        )
        await s.commit()
    if threads is not None:
        threads.append(report.thread_id)
    return report
