"""assemble node persistence (RP-14) against the migrated test Postgres.

Cases: a first assembly writes sections (version 1), section versions, labelled sources, links
and claims; a revision of one section gives only that section a new version, keeps every label
and leaves the other section byte-identical; a failure during the write rolls everything back,
leaving the previous version intact; another user's report is a ReportNotFound and nothing is
written; a targeted section that comes out unchanged keeps its version but gets its status
back from `drafting`; an ingested report re-ingests only the changed sections in the same
transaction (a failed re-ingest rolls the assembly back).

The node commits on its own sessions, so each test creates its own user and report and
deletes them afterwards (the rest cascades).
"""

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.research.nodes import assemble
from app.agents.research.nodes.assemble import assemble_report
from app.agents.research.state import (
    DraftSentence,
    Evidence,
    FeedbackAction,
    Outline,
    OutlineSection,
    SectionDraft,
    SourceRecord,
)
from app.db.models import (
    Claim,
    KbChunk,
    PipelineVersion,
    Report,
    Section,
    SectionSource,
    SectionStatus,
    SectionVersion,
    Source,
    User,
)
from app.kb.ingest import ingest_report
from app.providers.embeddings import FakeEmbedder
from app.quota import ReportNotFound

A, B = uuid.uuid4().hex, uuid.uuid4().hex


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Async sessions on the migrated test database (`engine` runs the migrations)."""
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def owner(sessions: async_sessionmaker) -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    """(user_id, report_id) of a fresh report, removed after the test."""
    async with sessions() as s, s.begin():
        user_id = await s.scalar(
            insert(User)
            .values(email=f"assemble-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        report_id = await s.scalar(
            insert(Report)
            .values(
                user_id=user_id,
                topic="Battery swapping",
                thread_id=uuid.uuid4().hex,
                pipeline_version=PipelineVersion.v2,
            )
            .returning(Report.id)
        )
    yield user_id, report_id
    async with sessions() as s, s.begin():
        await s.execute(delete(User).where(User.id == user_id))


def src(key: str) -> SourceRecord:
    return SourceRecord(
        source_key=key, url=f"https://{key}.example.test/", domain=f"{key}.example.test"
    )


def section(section_id: str, text: str, keys: list[str]) -> SectionDraft:
    return SectionDraft(
        section_id=section_id,
        title=f"Section {section_id[:4]}",
        sentences=[DraftSentence(text=text, evidence_ids=[f"e-{k}" for k in keys])],
        evidence=[Evidence(id=f"e-{k}", source_key=k, text="passage") for k in keys],
        status=SectionStatus.weak,
    )


def make_state(owner, *drafts: SectionDraft, feedback: FeedbackAction | None = None) -> dict:
    user_id, report_id = owner
    state = {
        "user_id": str(user_id),
        "report_id": str(report_id),
        "outline": Outline(
            sections=[
                OutlineSection(id=d.section_id, title="t", subtopics=["a", "b"], queries=["q", "r"])
                for d in drafts
            ]
        ),
        "sections": {d.section_id: d for d in drafts},
        "sources": {k: src(k) for k in ("x", "y", "z")},
    }
    if feedback:
        state["feedback"] = feedback
    return state


def config(sessions: async_sessionmaker, **extra) -> dict:
    return {"configurable": {"sessionmaker": sessions, **extra}}


async def snapshot(sessions: async_sessionmaker, report_id: uuid.UUID) -> dict:
    async with sessions() as s:
        sections = {
            row.id.hex: (row.content, row.version)
            for row in await s.execute(
                select(Section.id, Section.content, Section.version).where(
                    Section.report_id == report_id
                )
            )
        }
        labels = {
            url: label
            for url, label in await s.execute(
                select(Source.url, Source.label).where(Source.report_id == report_id)
            )
        }
        versions = (
            await s.execute(
                select(
                    SectionVersion.section_id, SectionVersion.version, SectionVersion.change_request
                )
                .join(Section, Section.id == SectionVersion.section_id)
                .where(Section.report_id == report_id)
                .order_by(SectionVersion.section_id, SectionVersion.version)
            )
        ).all()
        claims = (
            await s.execute(
                select(Claim.section_id, Claim.section_version, Claim.sentence)
                .join(Section, Section.id == Claim.section_id)
                .where(Section.report_id == report_id)
            )
        ).all()
        links = (
            await s.execute(
                select(SectionSource.section_id, Source.label)
                .join(Source, Source.id == SectionSource.source_id)
                .where(Source.report_id == report_id)
            )
        ).all()
    return {
        "sections": sections,
        "labels": labels,
        "versions": [(sid.hex, v, cr) for sid, v, cr in versions],
        "claims": sorted((sid.hex, v, t) for sid, v, t in claims),
        "links": sorted((sid.hex, label) for sid, label in links),
    }


async def test_first_assembly_writes_everything(sessions, owner) -> None:
    await assemble_report(
        make_state(owner, section(A, "Alpha.", ["x"]), section(B, "Beta.", ["y", "x"])),
        config(sessions),
    )
    snap = await snapshot(sessions, owner[1])
    assert snap["sections"] == {A: ("Alpha. [1]", 1), B: ("Beta. [1][2]", 1)}
    # z was fetched but never cited: stored, unlabelled.
    assert snap["labels"] == {
        "https://x.example.test/": "S1",
        "https://y.example.test/": "S2",
        "https://z.example.test/": None,
    }
    assert sorted(snap["versions"]) == sorted([(A, 1, None), (B, 1, None)])
    assert snap["claims"] == sorted([(A, 1, "Alpha."), (B, 1, "Beta."), (B, 1, "Beta.")])
    assert snap["links"] == sorted([(A, "S1"), (B, "S1"), (B, "S2")])


async def test_revision_versions_only_the_edited_section_and_keeps_labels(sessions, owner) -> None:
    await assemble_report(
        make_state(owner, section(A, "Alpha.", ["x"]), section(B, "Beta.", ["y"])),
        config(sessions),
    )
    before = await snapshot(sessions, owner[1])

    edit = FeedbackAction(action="edit_section", section_ids=[A], instructions="cite more")
    await assemble_report(
        make_state(
            owner,
            section(A, "Alpha, revised.", ["z", "x"]),
            section(B, "Beta.", ["y"]),
            feedback=edit,
        ),
        config(sessions),
    )
    after = await snapshot(sessions, owner[1])

    assert after["sections"][A] == ("Alpha, revised. [1][3]", 2)
    assert after["sections"][B] == before["sections"][B]  # byte-identical, still version 1
    assert after["labels"] == {**before["labels"], "https://z.example.test/": "S3"}
    assert (A, 2, "cite more") in after["versions"] and (B, 2, None) not in after["versions"]
    assert (A, 1, "Alpha.") in after["claims"] and (A, 2, "Alpha, revised.") in after["claims"]
    assert sorted(link for link in after["links"] if link[0] == A) == [(A, "S1"), (A, "S3")]

    # A targeted section that re-runs to the same text keeps its version, but the `drafting`
    # status the API set when it accepted the request is replaced by the draft's (RP-21).
    async with sessions() as s, s.begin():
        await s.execute(
            update(Section).where(Section.id == uuid.UUID(hex=B)).values(status="drafting")
        )
    same = FeedbackAction(action="edit_section", section_ids=[B], instructions="again")
    await assemble_report(
        make_state(
            owner,
            section(A, "Alpha, revised.", ["z", "x"]),
            section(B, "Beta.", ["y"]),
            feedback=same,
        ),
        config(sessions),
    )
    assert (await snapshot(sessions, owner[1]))["sections"] == after["sections"]
    async with sessions() as s:
        status = await s.scalar(select(Section.status).where(Section.id == uuid.UUID(hex=B)))
    assert status == SectionStatus.weak


async def test_failure_during_write_rolls_back_to_the_previous_version(
    sessions, owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    await assemble_report(make_state(owner, section(A, "Alpha.", ["x"])), config(sessions))
    before = await snapshot(sessions, owner[1])

    real_save = assemble.reports.save_assembly

    async def save_then_fail(session: AsyncSession, *args, **kwargs) -> None:
        await real_save(session, *args, **kwargs)  # everything is written...
        raise RuntimeError("disk full")  # ...then the transaction fails

    monkeypatch.setattr(assemble.reports, "save_assembly", save_then_fail)
    with pytest.raises(RuntimeError, match="disk full"):
        await assemble_report(
            make_state(owner, section(A, "Alpha, revised.", ["y"])), config(sessions)
        )

    assert await snapshot(sessions, owner[1]) == before


async def test_another_users_report_is_not_found_and_untouched(sessions, owner) -> None:
    state = make_state(owner, section(A, "Alpha.", ["x"]))
    state["user_id"] = str(uuid.uuid4())
    with pytest.raises(ReportNotFound):
        await assemble_report(state, config(sessions))
    snap = await snapshot(sessions, owner[1])
    assert snap["sections"] == {} and snap["labels"] == {}


async def chunks(sessions: async_sessionmaker, report_id: uuid.UUID) -> dict[str, list]:
    """section id (hex) -> [(chunk id, content)] of the report's knowledge-base chunks."""
    async with sessions() as s:
        rows = await s.execute(
            select(KbChunk.section_id, KbChunk.id, KbChunk.content)
            .where(KbChunk.report_id == report_id)
            .order_by(KbChunk.id)
        )
    out: dict[str, list] = {}
    for section_id, chunk_id, content in rows:
        out.setdefault(section_id.hex, []).append((chunk_id, content))
    return out


async def test_ingested_report_reingests_only_changed_sections_in_the_same_transaction(
    sessions, owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(sessions, embedder=FakeEmbedder())
    await assemble_report(
        make_state(owner, section(A, "Alpha.", ["x"]), section(B, "Beta.", ["y"])), cfg
    )
    assert await chunks(sessions, owner[1]) == {}  # not ingested yet: nothing is chunked

    async with sessions() as s, s.begin():  # the user ingests the report (RP-39)
        await ingest_report(s, owner[1], embedder=FakeEmbedder())
    before = await chunks(sessions, owner[1])

    await assemble_report(
        make_state(owner, section(A, "Alpha, revised.", ["x"]), section(B, "Beta.", ["y"])), cfg
    )
    after = await chunks(sessions, owner[1])
    assert after[B] == before[B]  # untouched section keeps its exact chunk rows
    assert "Alpha, revised." in " ".join(c for _, c in after[A])

    # A failing re-ingest rolls the whole assembly back, sections included.
    async def ingest_fails(*args, **kwargs) -> int:
        raise RuntimeError("embedding model missing")

    monkeypatch.setattr(assemble, "ingest_report", ingest_fails)
    snap = await snapshot(sessions, owner[1])
    with pytest.raises(RuntimeError, match="embedding model missing"):
        await assemble_report(
            make_state(owner, section(A, "Alpha, third.", ["x"]), section(B, "Beta.", ["y"])), cfg
        )
    assert await snapshot(sessions, owner[1]) == snap
    assert await chunks(sessions, owner[1]) == after
