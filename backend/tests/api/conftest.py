"""Shared fixtures of the API tests (RP-21, RP-37): the app with its real lifespan (database,
checkpointer, Redis) and a fake job queue, the built-in local user and another user.

Settings are given explicitly (never a developer's `.env`).
"""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import Engine, delete

from app.config import Settings
from app.db.models import User
from app.deps import LOCAL_USER_ID
from app.main import create_app
from tests.db.factories import add_user

REPORTS_PER_DAY = 2
FEEDBACK_PER_REPORT = 1


# ------------------------------------------------------------------------------------ fixtures


@dataclass
class FakeQueue:
    """Records enqueued jobs. Like arq, refuses (returns False for) a job whose id is already
    recorded: clear `jobs` to stand for the job having ended. `fail` makes the next enqueues
    raise like a Redis outage; `before` runs first (while the request's transaction is open)."""

    jobs: list[tuple[str, tuple[Any, ...], str | None]] = field(default_factory=list)
    fail: bool = False
    before: Callable[[str, tuple[Any, ...]], Awaitable[None]] | None = None

    async def enqueue(self, function: str, *args: Any, job_id: str | None = None) -> bool:
        if self.before is not None:
            await self.before(function, args)
        if self.fail:
            raise RedisConnectionError("refused")
        if job_id is not None and any(queued == job_id for *_, queued in self.jobs):
            return False
        self.jobs.append((function, args, job_id))
        return True


def _settings(database_url: str, redis_url: str, **overrides: Any) -> Settings:
    """Every value the API reads, given explicitly (never a developer's `.env`)."""
    values: dict[str, Any] = {
        "env": "test",
        "database_url": database_url,
        "redis_url": redis_url,
        "pipeline_version": "v2",
        "reports_per_day": REPORTS_PER_DAY,
        "feedback_per_report": FEEDBACK_PER_REPORT,
        "llm_calls_per_day": None,
    }
    return Settings(_env_file=None, **(values | overrides))


@dataclass
class Api:
    client: httpx.AsyncClient
    app: FastAPI
    queue: FakeQueue


@asynccontextmanager
async def _api(settings: Settings) -> AsyncIterator[Api]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        queue = FakeQueue()
        app.state.jobs = queue
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Api(client, app, queue)


@pytest.fixture
def cleanup(engine: Engine) -> Iterator[None]:
    """Removes the local user (and by cascade everything it owns) after the test."""
    yield
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == LOCAL_USER_ID))


@pytest.fixture
async def api(
    engine: Engine, database_url: str, redis_url: str, cleanup: None
) -> AsyncIterator[Api]:
    async with _api(_settings(database_url, redis_url)) as a:
        yield a


@pytest.fixture
def local_user(engine: Engine, cleanup: None) -> uuid.UUID:
    with engine.begin() as conn:
        return add_user(conn, user_id=LOCAL_USER_ID)


@pytest.fixture
def other_user(engine: Engine) -> Iterator[uuid.UUID]:
    with engine.begin() as conn:
        user_id = add_user(conn)
    yield user_id
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == user_id))
