"""Research graph on the real Postgres checkpointer (RP-15): a process restart between steps.

Each step opens a new connection, a new `AsyncPostgresSaver` and a new compiled graph, as a new
worker job would (ADR 0003), and the run still resumes where it paused. LLM, search, fetch,
embeddings and assemble are the same fakes as tests/agents/research/test_graph.py.
"""

import uuid

import pytest
from langgraph.types import Command
from sqlalchemy import Engine

from app.agents.research.graph import build_graph, postgres_checkpointer
from tests.agents.research.test_graph import Fakes, install_fakes, interrupt_value


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return install_fakes(monkeypatch)


async def test_run_resumes_after_a_process_restart(
    engine: Engine, database_url: str, fakes: Fakes
) -> None:
    config = {"configurable": {"thread_id": f"test-{uuid.uuid4().hex}"}}
    start = {"user_id": str(uuid.uuid4()), "report_id": str(uuid.uuid4()), "topic": "Heat pumps"}

    async with postgres_checkpointer(database_url) as saver:  # job 1: start_report
        app = build_graph(saver, assemble=fakes.assemble)
        outline = interrupt_value(await app.ainvoke(start, config))["outline"]

    async with postgres_checkpointer(database_url) as saver:  # job 2: approve the outline
        app = build_graph(saver, assemble=fakes.assemble)
        assert (await app.aget_state(config)).next == ("human_outline",)
        result = await app.ainvoke(Command(resume=outline), config)
        assert interrupt_value(result)["type"] == "feedback"

    async with postgres_checkpointer(database_url) as saver:  # job 3: finalize
        app = build_graph(saver, assemble=fakes.assemble)
        assert (await app.aget_state(config)).next == ("human_feedback",)
        await app.ainvoke(Command(resume={"action": "done"}), config)
        assert (await app.aget_state(config)).next == ()
        await saver.adelete_thread(config["configurable"]["thread_id"])

    assert len(fakes.assembled) == 1
