"""Retrieve the report chunks most similar to a question (RP-40), for the chat graph (RP-41).

`retrieve` embeds the question, takes the top-k chunks of **one report that belongs to the
user** by pgvector cosine distance, and returns them nearest first with a cosine-similarity
score (`1 - distance`). When `CHAT_MIN_SCORE` is set and even the best chunk scores below it,
the result is empty: that is the plan's chat gate (`max_score < CHAT_MIN_SCORE` → not found),
so the chat graph checks for an empty list and makes no answer LLM call.

Contract 3: an unknown report or another user's report raises `ReportNotFound` (a 404 for the
API), never another user's chunks; the SQL enforces ownership as well (`repositories.kb`).
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.repositories import kb, usage
from app.providers.embeddings import Embedder, get_embedder
from app.quota import ReportNotFound

TOP_K = 5


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: uuid.UUID
    section_id: uuid.UUID
    section_title: str
    content: str
    source_labels: list[str]
    urls: list[str]
    score: float  # cosine similarity, higher is closer


async def retrieve(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    question: str,
    *,
    k: int = TOP_K,
    embedder: Embedder | None = None,
    settings: Settings | None = None,
) -> list[RetrievedChunk]:
    """Up to `k` chunks of the user's report closest to `question`, nearest first.

    Returns `[]` for a report with no chunks (not ingested yet) or when the best chunk is below
    `CHAT_MIN_SCORE`. Raises `ReportNotFound` if the report isn't the user's. `session` must be
    in a transaction (an `AsyncSession` always is): see `repositories.kb.nearest_chunks`.
    """
    if k < 1:
        raise ValueError("k must be at least 1")
    min_score = (settings or get_settings()).chat_min_score
    vector = await (embedder or get_embedder(settings)).aembed_query(question)

    rows = await kb.nearest_chunks(session, user_id, report_id, vector, k)
    if not rows and not await usage.report_exists_for_user(session, user_id, report_id):
        raise ReportNotFound(report_id)

    chunks = [
        RetrievedChunk(
            chunk_id=row.id,
            section_id=row.section_id,
            section_title=row.meta.get("section_title", ""),
            content=row.content,
            source_labels=list(row.meta.get("source_labels", [])),
            urls=list(row.meta.get("urls", [])),
            score=1.0 - float(row.distance),
        )
        for row in rows
    ]
    # The plan's chat gate: the best score decides. Below it, nothing in the report is close
    # enough; otherwise the answer node gets the whole top-k, weaker neighbours included.
    if min_score is not None and chunks and chunks[0].score < min_score:
        return []
    return chunks
