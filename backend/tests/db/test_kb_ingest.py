"""Knowledge-base ingest (RP-39) against the migrated test database, with the fake embedder.

Behaviours covered: a full ingest writes chunks per section, none spanning two sections, with
metadata labels equal to the chunk's inline markers and their URLs, and sets `kb_ingested`;
re-ingesting an edited section replaces only that section's chunks; a section id from another
report is ignored (Contract 3).
"""

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import KbChunk, PipelineVersion, Report, Section, Source, User
from app.kb.chunking import CHUNK_SIZE, MARKER
from app.kb.ingest import ingest_report
from app.providers.embeddings import FakeEmbedder


def prose(topic: str, sentences: int) -> str:
    return " ".join(f"{topic} fact number {k} is cited [{k % 3 + 1}]." for k in range(sentences))


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Async sessions on the migrated test database (`engine` runs the migrations)."""
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def user(sessions: async_sessionmaker) -> AsyncIterator[uuid.UUID]:
    """A committed user, removed (with reports, sections and chunks) afterwards."""
    async with sessions() as s:
        user_id = await s.scalar(
            insert(User)
            .values(email=f"kb-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        await s.commit()
    yield user_id
    async with sessions() as s:
        await s.execute(delete(User).where(User.id == user_id))
        await s.commit()


async def _report(
    s: AsyncSession, user_id: uuid.UUID, contents: list[str]
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A report with sources S1..S3 and one section per content; returns its id and section ids."""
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
    for n in (1, 2, 3):
        await s.execute(
            insert(Source).values(
                report_id=report_id,
                label=f"S{n}",
                fetched_ok=True,
                url=f"https://example.test/{report_id}/{n}",
                domain="example.test",
            )
        )
    return report_id, [
        await s.scalar(
            insert(Section)
            .values(report_id=report_id, position=i, title=f"Section {i}", content=content)
            .returning(Section.id)
        )
        for i, content in enumerate(contents)
    ]


async def _chunks(s: AsyncSession, report_id: uuid.UUID) -> list[KbChunk]:
    rows = await s.scalars(select(KbChunk).where(KbChunk.report_id == report_id))
    return list(rows)


async def test_full_ingest_chunks_each_section_with_marker_metadata(
    sessions: async_sessionmaker, user: uuid.UUID
) -> None:
    contents = [prose("Alpha", 60), prose("Omega", 2)]
    async with sessions() as s:
        report_id, section_ids = await _report(s, user, contents)
        written = await ingest_report(s, report_id, embedder=FakeEmbedder())
        await s.commit()

        chunks = await _chunks(s, report_id)
        assert written == len(chunks) > len(contents)
        assert await s.scalar(select(Report.kb_ingested).where(Report.id == report_id))

    by_section = dict(zip(section_ids, contents, strict=True))
    titles = {sid: f"Section {i}" for i, sid in enumerate(section_ids)}
    assert {c.section_id for c in chunks} == set(section_ids)
    for chunk in chunks:
        assert len(chunk.content) <= CHUNK_SIZE
        assert chunk.content in by_section[chunk.section_id]  # never spans two sections
        labels = list(dict.fromkeys(f"S{n}" for n in MARKER.findall(chunk.content)))
        assert chunk.meta == {
            "section_id": str(chunk.section_id),
            "section_title": titles[chunk.section_id],
            "source_labels": labels,
            "urls": [f"https://example.test/{report_id}/{label[1:]}" for label in labels],
        }
        assert list(chunk.embedding) == pytest.approx(FakeEmbedder().embed_query(chunk.content))


async def test_reingest_replaces_only_the_edited_sections_chunks(
    sessions: async_sessionmaker, user: uuid.UUID
) -> None:
    async with sessions() as s:
        report_id, (edited, kept) = await _report(s, user, [prose("Alpha", 30), prose("Beta", 30)])
        other_report, (foreign,) = await _report(s, user, [prose("Gamma", 5)])
        await ingest_report(s, report_id, embedder=FakeEmbedder())
        await ingest_report(s, other_report, embedder=FakeEmbedder())
        await s.commit()
        before = {c.id: (c.section_id, c.content, c.meta) for c in await _chunks(s, report_id)}
        foreign_before = {c.id for c in await _chunks(s, other_report)}

        new_content = "Rewritten after feedback [2]."
        await s.execute(update(Section).where(Section.id == edited).values(content=new_content))
        written = await ingest_report(s, report_id, [edited, foreign], embedder=FakeEmbedder())
        await s.commit()
        s.expunge_all()

        after = {c.id: (c.section_id, c.content, c.meta) for c in await _chunks(s, report_id)}
        assert written == 1
        # the kept section's rows are untouched; the edited section has only its new chunk
        assert {k: v for k, v in after.items() if v[0] == kept} == {
            k: v for k, v in before.items() if v[0] == kept
        }
        edited_rows = [v for k, v in after.items() if v[0] == edited]
        assert [(content, meta["source_labels"]) for _, content, meta in edited_rows] == [
            (new_content, ["S2"])
        ]
        assert not set(after) & {k for k, v in before.items() if v[0] == edited}
        # a section id from another report changes nothing there
        assert {c.id for c in await _chunks(s, other_report)} == foreign_before
