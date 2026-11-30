"""Async database engine and sessions (RP-4), and the LangGraph checkpointer pool.

Uses the psycopg 3 driver (`postgresql+psycopg://`), the same driver the LangGraph Postgres
checkpointer uses, so the app needs only one Postgres driver.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    return create_async_engine(get_settings().database_url, pool_pre_ping=True)


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    """One session per request or job; usable as a FastAPI dependency."""
    async with get_sessionmaker()() as session:
        yield session


def psycopg_conninfo(database_url: str) -> str:
    """The SQLAlchemy URL (`postgresql+psycopg://…`) as a plain libpq URL for psycopg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(False)


@asynccontextmanager
async def open_checkpointer(
    database_url: str, *, serde: SerializerProtocol | None = None, max_size: int = 5
) -> AsyncIterator[AsyncPostgresSaver]:
    """A LangGraph `AsyncPostgresSaver` on a connection pool, its tables created if missing.

    Used by the API and the worker. Pass the research graph's `checkpoint_serde()` (its state
    types allow-list) wherever research checkpoints are loaded back. The connections get the
    options `AsyncPostgresSaver.from_conn_string` uses: autocommit so `setup()` can commit its
    tables, dict rows, and no server-side prepared statements.
    """
    pool = AsyncConnectionPool(
        psycopg_conninfo(database_url),
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    async with pool:
        checkpointer = AsyncPostgresSaver(pool, serde=serde)
        await checkpointer.setup()
        yield checkpointer
