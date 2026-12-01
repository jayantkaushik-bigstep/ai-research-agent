"""scripts/seed_demo.py (RP-52) against the real migrated Postgres.

LLM, search and fetch are the research-graph fakes from tests/agents/research/test_graph.py;
the analysis graph's LLM calls are faked the same way (a `RunnableLambda` per schema), since this
test is about the script's wiring (user, report, ingest, analysis), not the graphs' own decision
logic, which is covered where those graphs are tested. The embedder is the deterministic fake.

Cases: seeding two topics creates one finished, ingested, analysed report each, under one demo
user; seeding again for the same user (as a presenter re-running the script) adds another report
without duplicating the user row.
"""

import uuid

import pytest
from langchain_core.runnables import RunnableLambda
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.analysis import graph as analysis_graph
from app.agents.analysis.schemas import (
    OverallAnswer,
    RecommendationsAnswer,
    SentimentAnswer,
    SourceSentimentAnswers,
)
from app.db.models import Analysis, KbChunk, Report, ReportStatus, Section, User
from app.providers.embeddings import FakeEmbedder
from scripts import seed_demo
from tests.agents.research.test_graph import Fakes, install_fakes

ANALYSIS_ANSWERS = {
    SentimentAnswer: SentimentAnswer(sentiment="neutral", rationale="Balanced coverage."),
    SourceSentimentAnswers: SourceSentimentAnswers(sources=[]),
    OverallAnswer: OverallAnswer(sentiment="neutral", justification="Even-handed overall."),
    RecommendationsAnswer: RecommendationsAnswer(),
}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    """Research-graph fakes, plus a canned answer per analysis-graph schema."""
    f = install_fakes(monkeypatch)

    def get_llm(tier: str, *, schema: type):
        return RunnableLambda(lambda _: ANALYSIS_ANSWERS[schema])

    monkeypatch.setattr(analysis_graph, "get_llm", get_llm)
    return f


async def _reports_of(sessions: async_sessionmaker, user_id: uuid.UUID) -> list[Report]:
    async with sessions() as s:
        return list((await s.scalars(select(Report).where(Report.user_id == user_id))).all())


async def test_seeds_two_finished_ingested_analysed_reports_under_one_user(
    sessions: async_sessionmaker, database_url: str, fakes: Fakes
) -> None:
    user_id = uuid.uuid4()
    email = f"demo-{user_id.hex[:8]}@researchpilot.localhost"
    try:
        report_ids = await seed_demo.seed_demo(
            sessions,
            database_url,
            user_id,
            email,
            ["Heat pumps", "Battery swapping"],
            embedder=FakeEmbedder(),
        )

        assert len(report_ids) == 2
        assert len(set(report_ids)) == 2  # distinct reports

        async with sessions() as s:
            user = await s.get(User, user_id)
            assert user is not None and user.email == email

        for report_id in report_ids:
            async with sessions() as s:
                report = await s.get(Report, report_id)
                assert report is not None
                assert report.status == ReportStatus.done
                assert report.kb_ingested is True

                sections = await s.scalar(
                    select(func.count()).select_from(Section).where(Section.report_id == report_id)
                )
                assert sections and sections > 0

                chunks = await s.scalar(
                    select(func.count()).select_from(KbChunk).where(KbChunk.report_id == report_id)
                )
                assert chunks and chunks > 0

                analyses = await s.scalar(
                    select(func.count())
                    .select_from(Analysis)
                    .where(Analysis.report_id == report_id)
                )
                assert analyses == 1

        # Re-running for the same demo user adds a report without a second user row.
        more_ids = await seed_demo.seed_demo(
            sessions, database_url, user_id, email, ["Container shipping"], embedder=FakeEmbedder()
        )
        assert len(more_ids) == 1
        assert more_ids[0] not in report_ids
        assert len(await _reports_of(sessions, user_id)) == 3

        async with sessions() as s:
            user_count = await s.scalar(
                select(func.count()).select_from(User).where(User.id == user_id)
            )
            assert user_count == 1
    finally:
        async with sessions() as s:
            await s.execute(delete(User).where(User.id == user_id))
            await s.commit()
