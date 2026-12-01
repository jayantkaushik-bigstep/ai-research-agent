"""The arq worker end to end (RP-20): `worker_settings()` on the test Redis, with the real
research graph (fake LLM, search, fetch and embeddings, real assemble) on the test database.

Cases: a report goes start → outline pause → (approve) → feedback pause → (finalize) → done, one
arq job per step, with status and progress events and the sections stored; arq's "job started"
log line carries no resume value.
"""

import logging
import signal
import sys
import uuid

import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.research.graph import build_graph, checkpoint_serde
from app.db.models import Report, ReportStatus, RunEvent, Section
from app.db.session import open_checkpointer
from app.worker import main
from tests.agents.research.test_graph import PLANNED, install_fakes
from tests.worker.conftest import new_report, worker_settings_for_tests


async def test_the_worker_runs_a_report_through_both_pauses(
    engine: object,
    database_url: str,
    redis_url: str,
    sessions: async_sessionmaker,
    user: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    install_fakes(monkeypatch)  # also turns verification off (v1), as the settings below do
    if sys.platform == "win32":
        # arq's Worker.close() reads signal.SIGUSR1 when handle_signals=False (below), which
        # Windows's signal module doesn't define (RP-57); any real Signals member does, since
        # arq only uses it to name the shutdown log line and has no outstanding tasks to cancel
        # in burst mode.
        monkeypatch.setattr(signal, "SIGUSR1", signal.SIGTERM, raising=False)
    settings = worker_settings_for_tests(database_url, redis_url, pipeline_version="v1")
    queue = f"test-worker-{uuid.uuid4().hex}"
    report = await new_report(sessions, user)
    rid, uid = str(report.id), str(user)
    caplog.set_level(logging.INFO, logger="arq.worker")

    async def run(function: str, *args: object) -> ReportStatus:
        await pool.enqueue_job(function, *args)
        worker = Worker(
            **main.worker_settings(settings),
            queue_name=queue,
            burst=True,
            handle_signals=False,
            poll_delay=0.05,
            keep_result=0,
        )
        try:
            await worker.main()
        finally:
            await worker.close()
        assert worker.jobs_complete == 1
        async with sessions() as s:
            return await s.scalar(select(Report.status).where(Report.id == report.id))

    pool = await create_pool(RedisSettings.from_dsn(redis_url), default_queue_name=queue)
    thread = {"configurable": {"thread_id": report.thread_id}}
    try:
        assert await run("start_report", rid, uid) == ReportStatus.awaiting_outline
        async with open_checkpointer(database_url, serde=checkpoint_serde()) as saver:
            (pause,) = (await build_graph(saver).aget_state(thread)).interrupts
        outline = pause.value["outline"]

        approved = await run("resume_report", rid, uid, "k1", "outline", outline)
        assert approved == ReportStatus.awaiting_feedback
        assert await run("resume_report", rid, uid, "k2", "feedback", {"action": "done"}) == (
            ReportStatus.done
        )
    finally:
        await pool.aclose()
        async with open_checkpointer(database_url, serde=checkpoint_serde()) as saver:
            await saver.adelete_thread(report.thread_id)

    async with sessions() as s:
        rows = (
            await s.execute(
                select(RunEvent.type, RunEvent.payload)
                .where(RunEvent.report_id == report.id)
                .order_by(RunEvent.id)
            )
        ).all()
        sections = await s.scalar(select(func.count()).where(Section.report_id == report.id))
    statuses = [p["status"] for t, p in rows if t == "status"]
    assert statuses == ["planning", "awaiting_outline", "researching", "awaiting_feedback", "done"]
    steps = [p for t, p in rows if t == "progress"]
    total = len(PLANNED)
    assert steps[0] == {"stage": "researching", "completed": 0, "total": total}
    assert steps[-1] == {"stage": "researching", "completed": total, "total": total}
    assert sections == total

    started = [r for r in caplog.records if r.msg == main._JOB_START_FORMAT]
    assert len(started) == 3
    assert all(r.args[2] == "…" for r in started)
    assert not any(title in r.getMessage() for r in caplog.records for title in PLANNED)
