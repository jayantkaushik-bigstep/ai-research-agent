"""Postgres page cache for the safe fetcher (RP-7), against the migrated test database.

The cache commits on its own sessions, so each test uses unique URLs and deletes its rows.

Behaviours covered: a stored page reads back; a second write overwrites the first; an entry
older than the TTL reads as missing.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import Engine, delete, func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import FetchCache
from app.db.repositories.fetch_cache import PostgresPageCache
from app.providers.fetch import CachedPage, url_hash


@pytest.fixture
async def sessionmaker(
    engine: Engine, database_url: str
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Async sessions on the test database. Depends on `engine`, which runs the migrations."""
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def url(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[str]:
    page = f"https://example.test/{uuid.uuid4().hex}"
    yield page
    async with sessionmaker() as session:
        await session.execute(delete(FetchCache).where(FetchCache.url_hash == url_hash(page)))
        await session.commit()


async def test_stored_page_reads_back_and_overwrites(
    sessionmaker: async_sessionmaker[AsyncSession], url: str
) -> None:
    cache = PostgresPageCache(sessionmaker)
    assert await cache.get(url) is None

    await cache.put(url, "first version", 200)
    assert await cache.get(url) == CachedPage(text="first version", http_status=200)

    await cache.put(url, "second version", 203)
    assert await cache.get(url) == CachedPage(text="second version", http_status=203)


async def test_entry_older_than_ttl_reads_as_missing(
    sessionmaker: async_sessionmaker[AsyncSession], url: str
) -> None:
    cache = PostgresPageCache(sessionmaker, ttl=timedelta(days=7))
    await cache.put(url, "old page", 200)
    async with sessionmaker() as session:
        await session.execute(
            update(FetchCache)
            .where(FetchCache.url_hash == url_hash(url))
            .values(fetched_at=func.now() - timedelta(days=8))
        )
        await session.commit()

    assert await cache.get(url) is None
