"""Postgres-backed page cache for the safe fetcher (RP-7).

`fetch_cache` is shared across users and holds public pages only, so it has no `user_id`.
Entries older than the TTL count as missing and are overwritten by the next successful fetch.
Each read and write uses its own short session and commits at once, so the cache never joins
(or rolls back with) the caller's transaction.
"""

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import FetchCache
from app.providers.fetch import CachedPage, url_hash

DEFAULT_TTL = timedelta(days=7)


class PostgresPageCache:
    """Implements `app.providers.fetch.PageCache` on the `fetch_cache` table."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], ttl: timedelta = DEFAULT_TTL
    ) -> None:
        self._sessionmaker = sessionmaker
        self._ttl = ttl

    async def get(self, url: str) -> CachedPage | None:
        query = select(FetchCache.extracted_text, FetchCache.http_status).where(
            FetchCache.url_hash == url_hash(url),
            FetchCache.fetched_at > func.now() - self._ttl,
            FetchCache.extracted_text.is_not(None),
        )
        async with self._sessionmaker() as session:
            row = (await session.execute(query)).one_or_none()
        if row is None:
            return None
        return CachedPage(text=row.extracted_text, http_status=row.http_status)

    async def put(self, url: str, text: str, http_status: int | None) -> None:
        values = {"extracted_text": text, "http_status": http_status, "fetched_at": func.now()}
        stmt = (
            insert(FetchCache)
            .values(url_hash=url_hash(url), url=url, **values)
            .on_conflict_do_update(index_elements=[FetchCache.url_hash], set_=values)
        )
        async with self._sessionmaker() as session:
            await session.execute(stmt)
            await session.commit()
