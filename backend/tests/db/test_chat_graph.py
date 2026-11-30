"""Chat graph (RP-41) end to end on the test Postgres: an ingested report, the real retriever and
a real `AsyncPostgresSaver`. Only the LLMs are fakes.

Cases: a question is answered from the report with its real source label and URL; after a
process restart (new connection, saver and graph) the session's memory is still there, so the
follow-up is condensed with the first question.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from sqlalchemy import Engine, delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.chat import graph as chat_graph
from app.agents.chat.graph import build_chat_graph, chat_checkpoint_serde
from app.agents.research.graph import postgres_checkpointer
from app.db.models import PipelineVersion, Report, Section, Source, User
from app.kb.ingest import ingest_report
from app.providers.embeddings import FakeEmbedder


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def ingested(sessions: async_sessionmaker) -> AsyncIterator[dict[str, str]]:
    """A user's report with one cited section, ingested into its KB; removed afterwards."""
    async with sessions() as s, s.begin():
        user_id = await s.scalar(
            insert(User)
            .values(email=f"chat-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        report_id = await s.scalar(
            insert(Report)
            .values(
                user_id=user_id,
                topic="Electric scooters in India",
                thread_id=uuid.uuid4().hex,
                pipeline_version=PipelineVersion.v2,
            )
            .returning(Report.id)
        )
        section_id = await s.scalar(
            insert(Section)
            .values(
                report_id=report_id,
                position=0,
                title="Costs",
                content="An electric scooter costs about one lakh rupees. [1]",
            )
            .returning(Section.id)
        )
        await s.execute(
            insert(Source).values(
                report_id=report_id,
                label="S1",
                url="https://prices.example.test/scooters",
                domain="prices.example.test",
                fetched_ok=True,
            )
        )
        await ingest_report(s, report_id, embedder=FakeEmbedder())
    yield {"user_id": str(user_id), "report_id": str(report_id), "section_id": str(section_id)}
    async with sessions() as s, s.begin():
        await s.execute(delete(User).where(User.id == user_id))


@pytest.fixture
def condensed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fake LLMs: the answer cites the first passage; returns the condense prompts seen."""
    prompts: list[str] = []

    def get_llm(tier: str, schema: type | None = None) -> Any:
        if tier == "fast":
            return RunnableLambda(lambda p: prompts.append(p.to_string()) or "standalone?")
        return RunnableLambda(lambda _: "It costs about one lakh rupees [C1].")

    monkeypatch.setattr(chat_graph, "get_llm", get_llm)
    return prompts


async def test_answers_from_the_report_and_remembers_across_a_restart(
    sessions, database_url: str, ingested: dict[str, str], condensed: list[str]
) -> None:
    thread_id = f"test-chat-{uuid.uuid4().hex}"
    config = {
        "configurable": {
            "thread_id": thread_id,
            "sessionmaker": sessions,
            "embedder": FakeEmbedder(),
        }
    }
    ids = {"user_id": ingested["user_id"], "report_id": ingested["report_id"]}

    async with postgres_checkpointer(database_url, serde=chat_checkpoint_serde()) as saver:
        app = build_chat_graph(saver)
        first = (await app.ainvoke({**ids, "question": "How much does a scooter cost?"}, config))[
            "answer"
        ]

    assert not first.not_found
    assert first.content == "It costs about one lakh rupees [S1]."
    (citation,) = first.citations
    assert (citation.section_id, citation.section_title) == (ingested["section_id"], "Costs")
    assert (citation.source_label, citation.source_url) == (
        "S1",
        "https://prices.example.test/scooters",
    )
    assert condensed == []  # the first question needs no rewrite

    async with postgres_checkpointer(database_url, serde=chat_checkpoint_serde()) as saver:
        app = build_chat_graph(saver)  # a new process: new connection, saver and graph
        await app.ainvoke({**ids, "question": "and to charge it?"}, config)
        (prompt,) = condensed
        assert "User: How much does a scooter cost?" in prompt
        assert "Assistant: It costs about one lakh rupees [S1]." in prompt
        await saver.adelete_thread(thread_id)
