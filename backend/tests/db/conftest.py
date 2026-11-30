"""Fixtures for tests against a real Postgres + pgvector (RP-4).

The migrated `engine` fixture lives in tests/conftest.py, so API tests can use it too.
"""

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import Connection, Engine, delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import User


@pytest.fixture
def conn(engine: Engine) -> Iterator[Connection]:
    """A connection whose work is rolled back after each test."""
    with engine.connect() as connection:
        transaction = connection.begin()
        yield connection
        transaction.rollback()


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Async sessions on the migrated test database (`engine` runs the migrations)."""
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


async def _new_user(sessions: async_sessionmaker) -> uuid.UUID:
    async with sessions() as s:
        user_id = await s.scalar(
            insert(User)
            .values(email=f"user-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        await s.commit()
    return user_id


async def _delete_users(sessions: async_sessionmaker, ids: list[uuid.UUID]) -> None:
    async with sessions() as s:
        await s.execute(delete(User).where(User.id.in_(ids)))
        await s.commit()


@pytest.fixture
async def user(sessions: async_sessionmaker) -> AsyncIterator[uuid.UUID]:
    """A committed user, removed (with everything it owns, by cascade) afterwards."""
    user_id = await _new_user(sessions)
    yield user_id
    await _delete_users(sessions, [user_id])


@pytest.fixture
async def users(sessions: async_sessionmaker) -> AsyncIterator[list[uuid.UUID]]:
    """Two committed users (for isolation tests), removed with everything under them afterwards."""
    ids = [await _new_user(sessions), await _new_user(sessions)]
    yield ids
    await _delete_users(sessions, ids)
