"""Knowledge-base retriever (RP-40) against the migrated test database, with fixed vectors.

Behaviours covered (no existing test covers retrieval, so this file is new):
- isolation: another user's report and an unknown report raise `ReportNotFound`, and the SQL
  alone returns nothing for them (Contract 3, the "cross-user retrieval" watch item); another
  report of the same user never leaks in
- ordering: nearest first, score = cosine similarity, `k` caps the result
- threshold: `CHAT_MIN_SCORE` gates on the best chunk (plan: `max_score < CHAT_MIN_SCORE` → not
  found): below it the result is empty, at or above it the whole top-k returns; unset, no gate
- `k` larger than the report's chunks returns them all; an owned report with no chunks returns
  `[]`; `k < 1` is refused
- chunks from several sections keep their own section, title, labels and URLs
- index use: with the other plans disabled the query runs on the HNSW index, and the selective
  `report_id` filter still yields `k` rows (iterative scan; without it HNSW returns ~0 here)

Vectors are built in the plane of two basis axes, so the cosine similarity to the query (axis 0)
is exactly `cos(angle)` and the expected order is known.
"""

import math
import uuid

import pytest
from sqlalchemy import insert, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import EMBEDDING_DIM, KbChunk, PipelineVersion, Report, Section
from app.db.repositories.kb import nearest_chunks, nearest_chunks_query
from app.kb.retriever import TOP_K, retrieve
from app.providers.embeddings import FakeEmbedder
from app.quota import ReportNotFound


def at_angle(degrees: float, axis: int = 1) -> list[float]:
    """A unit vector whose cosine similarity to the query (axis 0) is cos(degrees)."""
    v = [0.0] * EMBEDDING_DIM
    v[0] = math.cos(math.radians(degrees))
    v[axis] = math.sin(math.radians(degrees))
    return v


class QueryEmbedder(FakeEmbedder):
    """Embeds every question as the query vector (axis 0)."""

    def embed_query(self, text: str) -> list[float]:
        return at_angle(0)


def settings(**values: float) -> Settings:
    return Settings(_env_file=None, **values)


async def add_report(
    s: AsyncSession, user_id: uuid.UUID, angles_by_section: list[list[float]]
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A report with one section per list and one chunk per angle; returns its id and sections.

    Chunk content is `"<section>:<angle>"`, metadata looks like ingest's (RP-39)."""
    report_id = await s.scalar(
        insert(Report)
        .values(
            user_id=user_id,
            topic="kb",
            thread_id=uuid.uuid4().hex,
            pipeline_version=PipelineVersion.v2,
        )
        .returning(Report.id)
    )
    section_ids = []
    for position, angles in enumerate(angles_by_section):
        section_id = await s.scalar(
            insert(Section)
            .values(report_id=report_id, position=position, title=f"Section {position}")
            .returning(Section.id)
        )
        section_ids.append(section_id)
        label = f"S{position + 1}"
        if angles:
            await s.execute(
                insert(KbChunk),
                [
                    {
                        "report_id": report_id,
                        "section_id": section_id,
                        "content": f"{position}:{angle:g}",
                        "embedding": at_angle(angle, axis=1 + i % (EMBEDDING_DIM - 1)),
                        "meta": {
                            "section_id": str(section_id),
                            "section_title": f"Section {position}",
                            "source_labels": [label],
                            "urls": [f"https://example.test/{report_id}/{label}"],
                        },
                    }
                    for i, angle in enumerate(angles)
                ],
            )
    await s.commit()
    return report_id, section_ids


async def ask(s: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID, **kw) -> list:
    kw.setdefault("settings", settings())
    return await retrieve(s, user_id, report_id, "a question", embedder=QueryEmbedder(), **kw)


async def test_another_users_or_unknown_report_returns_no_chunks(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    alice, bob = users
    async with sessions() as s:
        alices_report, _ = await add_report(s, alice, [[0, 10, 20]])
        bobs_report, _ = await add_report(s, bob, [[5]])

        assert [c.content for c in await ask(s, alice, alices_report)] == ["0:0", "0:10", "0:20"]
        assert [c.content for c in await ask(s, bob, bobs_report)] == ["0:5"]
        for user_id, report_id in ((bob, alices_report), (alice, uuid.uuid4())):
            with pytest.raises(ReportNotFound):
                await ask(s, user_id, report_id)
            # the SQL enforces ownership on its own, not just the retriever's check
            assert await nearest_chunks(s, user_id, report_id, at_angle(0), TOP_K) == []


async def test_ranks_nearest_first_and_caps_at_k(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    async with sessions() as s:
        report_id, _ = await add_report(s, users[0], [[60, 0, 80, 30, 45, 10, 70]])
        other_report, _ = await add_report(s, users[0], [[1, 2]])  # same user, closer chunks

        top = await ask(s, users[0], report_id)
        assert [c.content for c in top] == ["0:0", "0:10", "0:30", "0:45", "0:60"]
        assert len(top) == TOP_K
        assert [c.score for c in top] == pytest.approx(
            [math.cos(math.radians(a)) for a in (0, 10, 30, 45, 60)], abs=1e-6
        )
        assert [c.content for c in await ask(s, users[0], report_id, k=2)] == ["0:0", "0:10"]
        # k larger than the report's chunks returns all of them
        assert len(await ask(s, users[0], report_id, k=50)) == 7
        assert len(await ask(s, users[0], other_report, k=50)) == 2
        with pytest.raises(ValueError, match="k must be"):
            await ask(s, users[0], report_id, k=0)


async def test_chat_min_score_gates_on_the_best_chunk(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    async with sessions() as s:
        # best scores: cos 50° ≈ 0.643 and cos 70° ≈ 0.342
        close, _ = await add_report(s, users[0], [[50, 70, 85]])
        far, _ = await add_report(s, users[0], [[70, 89]])
        gate = settings(chat_min_score=0.5)

        # the best chunk passes: the whole top-k comes back, weaker neighbours included
        top = await ask(s, users[0], close, settings=gate)
        assert [c.content for c in top] == ["0:50", "0:70", "0:85"]
        # nothing close enough: empty, which the chat graph turns into "not covered"
        assert await ask(s, users[0], far, settings=gate) == []
        assert len(await ask(s, users[0], far)) == 2  # unset: no gate
        # a best score equal to the threshold passes
        at_threshold = settings(chat_min_score=top[0].score)
        assert len(await ask(s, users[0], close, settings=at_threshold)) == 3


async def test_owned_report_without_chunks_returns_empty(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    async with sessions() as s:
        report_id, _ = await add_report(s, users[0], [[]])
        assert await ask(s, users[0], report_id) == []


async def test_chunks_from_several_sections_keep_their_metadata(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    async with sessions() as s:
        report_id, section_ids = await add_report(s, users[0], [[40], [10], [25, 80]])

        top = await ask(s, users[0], report_id)
        assert [(c.content, c.section_id) for c in top] == [
            ("1:10", section_ids[1]),
            ("2:25", section_ids[2]),
            ("0:40", section_ids[0]),
            ("2:80", section_ids[2]),
        ]
        first = top[0]
        assert first.section_title == "Section 1"
        assert first.source_labels == ["S2"]
        assert first.urls == [f"https://example.test/{report_id}/S2"]


async def test_hnsw_plan_still_fills_k_under_a_selective_report_filter(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    async with sessions() as s:
        # 400 chunks closer to the query in another report, so a plain HNSW scan (ef_search 40)
        # would see only those and filter all of them out
        await add_report(s, users[0], [[i % 20 / 10 for i in range(400)]])
        report_id, _ = await add_report(s, users[0], [[30, 40, 50, 60, 70, 80]])

        # Leave the planner only the HNSW index (the default plan here is the report_id B-tree
        # plus an exact sort). SET LOCAL lasts until the session's transaction ends.
        for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
            await s.execute(text(f"SET LOCAL {setting} = off"))
        query = nearest_chunks_query(users[0], report_id, at_angle(0), TOP_K)
        sql = query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        plan = "\n".join((await s.execute(text(f"EXPLAIN {sql}"))).scalars())
        assert "ix_kb_chunks_embedding_hnsw" in plan

        top = await ask(s, users[0], report_id)
        assert [c.content for c in top] == ["0:30", "0:40", "0:50", "0:60", "0:70"]
