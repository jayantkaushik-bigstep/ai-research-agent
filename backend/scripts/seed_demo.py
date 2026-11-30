"""Demo safety net (RP-52): a demo user plus pre-generated reports with analysis and an
ingested knowledge base, so the live presentation still works if a free tier is rate-limited
that day.

Drives the research, ingest and analysis graphs directly, in-process -- the same code the
worker runs, without going through arq or the API -- so it needs no quota and spends none of
the built-in user's daily caps (`app.quota` is never called here; that's an API-layer gate on
work enqueued for a live user, not on an offline admin tool preparing a fallback ahead of time).

Needs the real stack ready ahead of time, not the fake one: `make up`, `make migrate`,
`make embedding-model`, and real `LLM_PROVIDER` / `SEARCH_PROVIDER` keys in `.env` (a demo
prepared with the fake providers would have nothing worth presenting).

Usage (from backend/):  uv run python scripts/seed_demo.py [TOPIC ...]
(default: two canned topics, see DEFAULT_TOPICS)
"""

import argparse
import asyncio
import sys
import uuid
from collections.abc import Sequence

from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.analysis.graph import build_analysis_graph
from app.agents.research.graph import build_graph, postgres_checkpointer
from app.config import get_settings
from app.db.models import PipelineVersion, ReportStatus
from app.db.repositories import reports as reports_repo
from app.db.repositories import users as users_repo
from app.db.session import get_sessionmaker
from app.deps import LOCAL_USER_EMAIL, LOCAL_USER_ID, LOCAL_USER_PASSWORD_HASH
from app.kb.ingest import ingest_report
from app.providers.embeddings import Embedder, get_embedder

DEFAULT_TOPICS = [
    "How offshore wind turbines are installed and maintained",
    "The economics and safety record of small modular nuclear reactors",
]


def _interrupt_value(result: dict) -> dict:
    (pending,) = result["__interrupt__"]
    return pending.value


async def seed_report(
    sessionmaker: async_sessionmaker[AsyncSession],
    database_url: str,
    user_id: uuid.UUID,
    topic: str,
    *,
    embedder: Embedder | None = None,
) -> uuid.UUID:
    """Run one topic through the research graph to a finished, cited report, ingest it into the
    knowledge base and analyse it. Returns the report's id."""
    async with sessionmaker() as session:
        report = await reports_repo.create_report(session, user_id, topic, PipelineVersion.v2)
        await session.commit()

    configurable: dict = {"thread_id": report.thread_id, "sessionmaker": sessionmaker}
    if embedder is not None:
        configurable["embedder"] = embedder
    config = {"configurable": configurable}
    start = {"user_id": str(user_id), "report_id": str(report.id), "topic": topic}

    # One connection for the whole run: unlike the worker (one job per pause, ADR 0003), a
    # script has no reason to reopen the checkpointer between steps.
    async with postgres_checkpointer(database_url) as saver:
        app = build_graph(saver)
        outline = _interrupt_value(await app.ainvoke(start, config))["outline"]
        feedback = _interrupt_value(await app.ainvoke(Command(resume=outline), config))
        if feedback.get("type") != "feedback":
            raise RuntimeError(f"expected a feedback pause, got {feedback!r}")
        await app.ainvoke(Command(resume={"action": "done"}), config)

    async with sessionmaker() as session:
        if not await reports_repo.set_status(session, user_id, report.id, ReportStatus.done):
            raise RuntimeError(f"report {report.id} vanished while seeding")
        await session.commit()

    async with sessionmaker() as session, session.begin():
        if await reports_repo.lock_report(session, user_id, report.id) is None:
            raise RuntimeError(f"report {report.id} vanished while seeding")
        await ingest_report(session, report.id, embedder=embedder)

    analysis_graph = build_analysis_graph(sessionmaker)
    await analysis_graph.ainvoke({"report_id": str(report.id), "user_id": str(user_id)}, {})

    return report.id


async def seed_demo(
    sessionmaker: async_sessionmaker[AsyncSession],
    database_url: str,
    user_id: uuid.UUID,
    user_email: str,
    topics: Sequence[str],
    *,
    embedder: Embedder | None = None,
) -> list[uuid.UUID]:
    """Create `user_id` if it doesn't exist yet, then seed one finished report per topic."""
    async with sessionmaker() as session:
        await users_repo.ensure_user(session, user_id, user_email, LOCAL_USER_PASSWORD_HASH)
        await session.commit()

    report_ids = []
    for topic in topics:
        print(f"Seeding: {topic!r} ...", file=sys.stderr)
        report_id = await seed_report(sessionmaker, database_url, user_id, topic, embedder=embedder)
        print(f"  done: report_id={report_id}", file=sys.stderr)
        report_ids.append(report_id)
    return report_ids


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "topics", nargs="*", default=DEFAULT_TOPICS, help="demo topics (default: two canned ones)"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    if "fake" in (settings.llm_provider, settings.search_provider, settings.embedding_provider):
        parser.error(
            "LLM_PROVIDER, SEARCH_PROVIDER and EMBEDDING_PROVIDER must be real providers in "
            ".env for a demo worth presenting (fake providers produce fake content)."
        )
    report_ids = asyncio.run(
        seed_demo(
            get_sessionmaker(),
            settings.database_url,
            LOCAL_USER_ID,
            LOCAL_USER_EMAIL,
            args.topics,
            embedder=get_embedder(settings),
        )
    )
    print(f"\nSeeded {len(report_ids)} report(s): {', '.join(str(i) for i in report_ids)}")


if __name__ == "__main__":
    main()
