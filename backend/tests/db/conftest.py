"""Fixtures for tests against a real Postgres + pgvector (RP-4).

Uses the production schema path (Alembic migrations, psycopg 3), never `create_all` or SQLite.
The database comes from the `database_url` fixture in tests/conftest.py (TEST_DATABASE_URL),
which refuses any database whose name lacks "test", because these tests drop every table.
"""

import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import User

BACKEND_DIR = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def engine(alembic_config: Config, database_url: str) -> Iterator[Engine]:
    """A freshly migrated database for the whole session."""
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    eng = create_engine(database_url)
    yield eng
    eng.dispose()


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


@pytest.fixture
async def user(sessions: async_sessionmaker) -> AsyncIterator[uuid.UUID]:
    """A committed user, removed (with everything it owns, by cascade) afterwards."""
    async with sessions() as s:
        user_id = await s.scalar(
            insert(User)
            .values(email=f"user-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        await s.commit()
    yield user_id
    async with sessions() as s:
        await s.execute(delete(User).where(User.id == user_id))
        await s.commit()
