"""Feedback through the whole research graph with the real assemble node (RP-16), against the
migrated test Postgres. LLM, search, fetch and embeddings are the fakes from
tests/agents/research/test_graph.py; the checkpointer is in memory.

Cases: editing section 3 leaves every other section's content and version byte-identical (and
gives section 3 version 2); removing a section keeps the labels of every other section's sources;
adding a section stores it at the chosen position.
"""

import uuid
from collections.abc import AsyncIterator

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import Engine, delete, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.research.graph import build_graph, checkpoint_serde
from app.agents.research.nodes.feedback import FeedbackDecision
from app.agents.research.state import Outline
from app.db.models import PipelineVersion, Report, Section, SectionSource, Source, User
from tests.agents.research.test_graph import Fakes, install_fakes, interrupt_value


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return install_fakes(monkeypatch)


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def run(sessions: async_sessionmaker, fakes: Fakes):
    """A research run on a fresh report, paused at feedback; the user is removed afterwards."""
    async with sessions() as s, s.begin():
        user_id = await s.scalar(
            insert(User)
            .values(email=f"feedback-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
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
    app = build_graph(InMemorySaver(serde=checkpoint_serde()))  # the real assemble node
    config = {"configurable": {"thread_id": uuid.uuid4().hex, "sessionmaker": sessions}}
    start = {"user_id": str(user_id), "report_id": str(report_id), "topic": "Battery swapping"}
    outline = Outline.model_validate(interrupt_value(await app.ainvoke(start, config))["outline"])
    await app.ainvoke(Command(resume=outline.model_dump()), config)
    yield app, config, report_id, outline
    async with sessions() as s, s.begin():
        await s.execute(delete(User).where(User.id == user_id))


async def stored(sessions: async_sessionmaker, report_id: uuid.UUID) -> dict:
    """section id (hex) -> (position, title, content, version, labels of its sources)."""
    async with sessions() as s:
        sections = (
            await s.execute(
                select(
                    Section.id, Section.position, Section.title, Section.content, Section.version
                ).where(Section.report_id == report_id)
            )
        ).all()
        links = (
            await s.execute(
                select(SectionSource.section_id, Source.label)
                .join(Source, Source.id == SectionSource.source_id)
                .where(Source.report_id == report_id)
            )
        ).all()
    labels: dict = {}
    for section_id, label in links:
        labels.setdefault(section_id, set()).add(label)
    return {
        row.id.hex: (row.position, row.title, row.content, row.version, labels.get(row.id, set()))
        for row in sections
    }


async def test_editing_section_three_leaves_the_others_byte_identical(sessions, run) -> None:
    app, config, report_id, outline = run
    before = await stored(sessions, report_id)
    third = outline.sections[2].id

    await app.ainvoke(Command(resume={"message": "More numbers", "section_id": third}), config)

    after = await stored(sessions, report_id)
    assert after[third][3] == 2 and after[third][2] != before[third][2]
    for section_id in before.keys() - {third}:
        assert after[section_id] == before[section_id]  # content, version, position, labels


async def test_removing_a_section_keeps_the_other_sections_labels(
    sessions, run, fakes: Fakes
) -> None:
    app, config, report_id, outline = run
    before = await stored(sessions, report_id)
    removed = outline.sections[1].id
    fakes.decision = FeedbackDecision(action="remove_section", section_ids=[removed])

    await app.ainvoke(Command(resume={"message": "Drop market size"}), config)

    after = await stored(sessions, report_id)
    assert removed not in after
    for section_id in after:
        assert after[section_id][4] == before[section_id][4]  # same labels
        assert after[section_id][2:4] == before[section_id][2:4]  # same content and version


async def test_added_section_is_stored_at_its_position(sessions, run, fakes: Fakes) -> None:
    app, config, report_id, outline = run
    fakes.decision = FeedbackDecision(
        action="add_section", new_section_title="Safety", insert_after=outline.sections[0].id
    )

    await app.ainvoke(Command(resume={"message": "Add a safety section"}), config)

    after = await stored(sessions, report_id)
    by_position = [title for _, (_, title, *_rest) in sorted(after.items(), key=lambda i: i[1][0])]
    assert by_position[:2] == [outline.sections[0].title, "Safety"]
    assert len(by_position) == 5
