"""Knowledge-base queries (RP-40): nearest chunks of one report by cosine distance.

Isolation (Contract 3): the chunk query itself checks that the report belongs to the user, so
a caller that forgets the ownership check still gets nothing from another user's report.

Index use. The query keeps the shape pgvector needs to use the HNSW `vector_cosine_ops` index:
`ORDER BY embedding <=> :query` (the bare operator, ascending) with a `LIMIT`. The ownership
check is an uncorrelated `EXISTS`, which Postgres runs once as an InitPlan, so it doesn't change
how `kb_chunks` is scanned. With a selective `report_id` filter the planner usually prefers the
`report_id` B-tree plus an exact sort, which is exact and cheap for a report's few hundred
chunks. When it does pick HNSW, pgvector filters *after* the index scan (only `ef_search` = 40
candidates by default), so a report holding a small share of all chunks could come back short
or empty; `hnsw.iterative_scan = strict_order` makes the scan continue until enough rows pass
the filter (bounded by `hnsw.max_scan_tuples`, 20,000 by default), keeping exact distance order.
"""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Row, Select, exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import KbChunk, Report


def nearest_chunks_query(
    user_id: uuid.UUID, report_id: uuid.UUID, embedding: Sequence[float], k: int
) -> Select[Any]:
    """The statement behind `nearest_chunks` (separate so tests can EXPLAIN it)."""
    distance = KbChunk.embedding.cosine_distance(list(embedding))
    owned = exists().where(Report.id == report_id, Report.user_id == user_id)
    return (
        select(
            KbChunk.id,
            KbChunk.section_id,
            KbChunk.content,
            KbChunk.meta,
            distance.label("distance"),
        )
        .where(KbChunk.report_id == report_id, owned)
        .order_by(distance)
        .limit(k)
    )


async def nearest_chunks(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    embedding: Sequence[float],
    k: int,
) -> Sequence[Row[Any]]:
    """The `k` chunks of the user's report closest to `embedding`, nearest first.

    Rows carry `id, section_id, content, meta, distance` (cosine distance, 0..2). An unknown
    report or another user's report returns no rows.

    Needs a transaction (an `AsyncSession` always has one): `SET LOCAL` on an autocommit
    connection only warns and does nothing, which would leave the HNSW path without iterative
    scans.
    """
    stmt = nearest_chunks_query(user_id, report_id, embedding, k)
    # Transaction-scoped: only affects HNSW scans, and only until the caller's transaction ends.
    await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    return (await session.execute(stmt)).all()
