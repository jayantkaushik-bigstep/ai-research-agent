"""Reports API (RP-21) against the throwaway test Postgres + Redis (`make test-deps`).

The app runs with its real lifespan (database, checkpointer, Redis); only the job queue is
swapped for `FakeQueue`, which records what would be enqueued (one test uses the real arq queue
on a random queue name, so no worker picks the job up).

Covered:
- create: 201 + `start_report` job; the local user's row is created once; topic trimmed and
  validated (5-200); over the daily cap or the LLM budget → 429 with `reset_at`, nothing created;
  enqueue failure → 503 with the quota use given back; the run lock is held until commit
- list and detail: own reports only, newest first; sections in order with cited labels, claims of
  the current version and labelled sources only; outline / clarification from the checkpoint
- delete: rows, `kb_chunks`, run events and the report's and its chats' checkpoint threads go;
  others stay; a running job or a chat answering a question → 409
- outline / feedback / finalize / retry: accepted (202) with the busy status set in the same
  transaction and a fresh resume key; wrong state → 409 with nothing enqueued; a repeated
  approval (also concurrent) → one job only; feedback quota per report → 429 (`reset_at` null)
- section versions oldest first; unknown or foreign report or section → 404 on every endpoint
- `GET /api/quota`
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from arq.connections import ArqRedis
from arq.jobs import Job, JobStatus
from fastapi import FastAPI
from langgraph.checkpoint.base import empty_checkpoint
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import Engine, delete, func, insert, select, text, update

from app.agents.research import state as research
from app.config import Settings
from app.db.models import (
    ChatSession,
    Claim,
    ClaimVerdict,
    KbChunk,
    Report,
    ReportStatus,
    RunEvent,
    Section,
    SectionSource,
    SectionStatus,
    SectionVersion,
    Source,
    Usage,
    User,
)
from app.db.repositories import reports as reports_repo
from app.deps import LOCAL_USER_EMAIL, LOCAL_USER_ID
from app.main import create_app
from app.quota import next_reset
from app.worker.queue import RESUME_REPORT, START_REPORT, ArqJobQueue
from tests.db.factories import add_report, add_section, add_source, add_user

REPORTS_PER_DAY = 2
FEEDBACK_PER_REPORT = 1


# ------------------------------------------------------------------------------------ fixtures


@dataclass
class FakeQueue:
    """Records enqueued jobs. `fail` makes the next enqueues raise like a Redis outage;
    `before` runs first (while the request's transaction is still open)."""

    jobs: list[tuple[str, tuple[Any, ...], str | None]] = field(default_factory=list)
    fail: bool = False
    before: Callable[[str, tuple[Any, ...]], Awaitable[None]] | None = None

    async def enqueue(self, function: str, *args: Any, job_id: str | None = None) -> None:
        if self.before is not None:
            await self.before(function, args)
        if self.fail:
            raise RedisConnectionError("refused")
        self.jobs.append((function, args, job_id))


def _settings(database_url: str, redis_url: str, **overrides: Any) -> Settings:
    """Every value the API reads, given explicitly (never a developer's `.env`)."""
    values: dict[str, Any] = {
        "env": "test",
        "database_url": database_url,
        "redis_url": redis_url,
        "pipeline_version": "v2",
        "reports_per_day": REPORTS_PER_DAY,
        "feedback_per_report": FEEDBACK_PER_REPORT,
        "llm_calls_per_day": None,
    }
    return Settings(_env_file=None, **(values | overrides))


@dataclass
class Api:
    client: httpx.AsyncClient
    app: FastAPI
    queue: FakeQueue


@asynccontextmanager
async def _api(settings: Settings) -> AsyncIterator[Api]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        queue = FakeQueue()
        app.state.jobs = queue
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Api(client, app, queue)


@pytest.fixture
def cleanup(engine: Engine) -> Iterator[None]:
    """Removes the local user (and by cascade everything it owns) after the test."""
    yield
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == LOCAL_USER_ID))


@pytest.fixture
async def api(
    engine: Engine, database_url: str, redis_url: str, cleanup: None
) -> AsyncIterator[Api]:
    async with _api(_settings(database_url, redis_url)) as a:
        yield a


@pytest.fixture
def local_user(engine: Engine, cleanup: None) -> uuid.UUID:
    with engine.begin() as conn:
        return add_user(conn, user_id=LOCAL_USER_ID)


@pytest.fixture
def other_user(engine: Engine) -> Iterator[uuid.UUID]:
    with engine.begin() as conn:
        user_id = add_user(conn)
    yield user_id
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == user_id))


def _report(engine: Engine, user_id: uuid.UUID, status: ReportStatus, **kw: Any) -> uuid.UUID:
    with engine.begin() as conn:
        return add_report(conn, user_id, status=status, **kw)


def _row(engine: Engine, model: Any, *where: Any) -> Any:
    with engine.connect() as conn:
        return conn.execute(select(model).where(*where)).first()


def _status(engine: Engine, report_id: uuid.UUID) -> ReportStatus:
    return _row(engine, Report, Report.id == report_id).status


def _thread(engine: Engine, report_id: uuid.UUID) -> str:
    return _row(engine, Report, Report.id == report_id).thread_id


def _reports_used(engine: Engine) -> int:
    with engine.connect() as conn:
        used = conn.scalar(select(Usage.reports).where(Usage.user_id == LOCAL_USER_ID))
    return used or 0


async def _save_checkpoint(api: Api, thread_id: str, values: dict[str, Any]) -> None:
    """A checkpoint on the thread holding `values`, as the research graph leaves at a pause."""
    checkpoint = empty_checkpoint()
    versions = dict.fromkeys(values, 1)
    checkpoint["channel_values"] = values
    checkpoint["channel_versions"] = versions
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    await api.app.state.checkpointer.aput(config, checkpoint, {}, versions)


_CHECKPOINT_ROWS = text(
    "SELECT (SELECT count(*) FROM checkpoints WHERE thread_id = :t)"
    " + (SELECT count(*) FROM checkpoint_blobs WHERE thread_id = :t)"
    " + (SELECT count(*) FROM checkpoint_writes WHERE thread_id = :t)"
)


async def _checkpoint_rows(engine: Engine, thread_id: str) -> int:
    with engine.connect() as conn:
        return conn.scalar(_CHECKPOINT_ROWS, {"t": thread_id})


def _outline(*ids: uuid.UUID | None) -> dict[str, Any]:
    sections = []
    for n, section_id in enumerate(ids):
        section: dict[str, Any] = {"title": f"  Part {n}  ", "subtopics": ["a"], "queries": []}
        if section_id is not None:
            section["id"] = str(section_id)
        sections.append(section)
    return {"sections": sections}


def _resume_args(job: tuple[str, tuple[Any, ...], str | None]) -> dict[str, Any]:
    function, args, job_id = job
    assert function == RESUME_REPORT
    report_id, user_id, key, pause, value = args
    assert job_id == f"resume:{report_id}:{key}"
    return {"report_id": report_id, "user_id": user_id, "key": key, "pause": pause, "value": value}


# --------------------------------------------------------------------------------- create


async def test_create_queues_the_report_and_creates_the_local_user_once(
    api: Api, engine: Engine
) -> None:
    first = await api.client.post("/api/reports", json={"topic": "  Heat pumps in cold climates  "})
    second = await api.client.post("/api/reports", json={"topic": "Battery swapping"})

    assert (first.status_code, second.status_code) == (201, 201)
    body = first.json()
    assert set(body) == {"id", "topic", "status", "created_at", "updated_at"}
    assert (body["topic"], body["status"]) == ("Heat pumps in cold climates", "queued")
    report = _row(engine, Report, Report.id == uuid.UUID(body["id"]))
    assert (report.user_id, report.thread_id, report.pipeline_version) == (
        LOCAL_USER_ID,
        report.id.hex,
        "v2",
    )
    assert api.queue.jobs[0] == (START_REPORT, (body["id"], str(LOCAL_USER_ID)), None)
    assert len(api.queue.jobs) == 2
    with engine.connect() as conn:
        users = conn.execute(select(User.email).where(User.id == LOCAL_USER_ID)).all()
    assert users == [(LOCAL_USER_EMAIL,)]
    assert _reports_used(engine) == 2


@pytest.mark.parametrize(
    "body",
    [
        {"topic": "abcd"},
        {"topic": "   abcd   "},  # trimmed before the length check
        {"topic": "x" * 201},
        {"topic": ""},
        {},
        {"topic": "Heat pumps", "user_id": str(uuid.uuid4())},  # unknown fields refused
    ],
)
async def test_create_validates_the_topic(api: Api, engine: Engine, body: dict) -> None:
    response = await api.client.post("/api/reports", json=body)
    assert response.status_code == 422
    assert set(response.json()) == {"error", "request_id"}
    assert api.queue.jobs == []


async def test_topic_of_exactly_the_limits_is_accepted(api: Api) -> None:
    for topic in ("x" * 5, "y" * 200):
        assert (await api.client.post("/api/reports", json={"topic": topic})).status_code == 201


async def test_over_the_daily_quota_is_429_with_reset_at(api: Api, engine: Engine) -> None:
    for _ in range(REPORTS_PER_DAY):
        assert (await api.client.post("/api/reports", json={"topic": "A topic"})).status_code == 201

    response = await api.client.post("/api/reports", json={"topic": "One too many"})

    assert response.status_code == 429
    body = response.json()
    assert body["error"] == "Daily report limit reached"
    assert datetime.fromisoformat(body["reset_at"]) == next_reset()
    assert int(response.headers["Retry-After"]) > 0
    assert len(api.queue.jobs) == REPORTS_PER_DAY
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Report)) == REPORTS_PER_DAY


@pytest.mark.parametrize(
    ("action", "status", "body"),
    [
        ("create", None, {"topic": "Heat pumps"}),
        ("outline", ReportStatus.awaiting_outline, _outline(None)),
        ("feedback", ReportStatus.awaiting_feedback, {"message": "More"}),
        ("retry", ReportStatus.failed, None),
    ],
)
async def test_llm_budget_used_up_is_429_and_gives_everything_back(
    engine: Engine,
    database_url: str,
    redis_url: str,
    cleanup: None,
    other_user: uuid.UUID,
    action: str,
    status: ReportStatus | None,
    body: Any,
) -> None:
    with engine.begin() as conn:  # someone else used today's whole budget
        conn.execute(
            insert(Usage).values(user_id=other_user, day=datetime.now(UTC).date(), llm_calls=5)
        )
        if status is not None:
            add_user(conn, user_id=LOCAL_USER_ID)
            report_id = add_report(conn, LOCAL_USER_ID, status=status)
    url = "/api/reports" if status is None else f"/api/reports/{report_id}/{action}"
    async with _api(_settings(database_url, redis_url, llm_calls_per_day=5)) as api:
        response = await api.client.post(url, json=body)

    assert response.status_code == 429
    assert response.json()["error"] == "The service has reached today's usage budget"
    assert api.queue.jobs == []
    assert _reports_used(engine) == 0
    if status is not None:
        row = _row(engine, Report, Report.id == report_id)
        assert (row.status, row.feedback_rounds) == (status, 0)


async def test_enqueue_failure_is_503_and_gives_the_quota_back(api: Api, engine: Engine) -> None:
    api.queue.fail = True

    response = await api.client.post("/api/reports", json={"topic": "Heat pumps"})

    assert response.status_code == 503
    assert set(response.json()) == {"error", "request_id"}
    assert _reports_used(engine) == 0
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(Report)) == 0


async def test_a_worker_faster_than_the_commit_defers_instead_of_missing_the_report(
    api: Api,
) -> None:
    """While the job is enqueued the new report isn't committed, and its run lock is held: a
    worker that picks the job up now can't take the lock, so it defers the job (RP-20) instead
    of finding no report and dropping it. The lock is released at commit."""
    seen: dict[str, Any] = {}

    async def as_the_worker(function: str, args: tuple[Any, ...]) -> None:
        report_id = uuid.UUID(args[0])
        async with api.app.state.sessionmaker() as worker, worker.begin():
            seen["visible"] = await reports_repo.get_report(worker, LOCAL_USER_ID, report_id)
            seen["lock_free"] = await reports_repo.try_lock_run(worker, report_id)

    api.queue.before = as_the_worker
    response = await api.client.post("/api/reports", json={"topic": "Heat pumps"})

    assert response.status_code == 201
    assert seen == {"visible": None, "lock_free": False}
    async with api.app.state.sessionmaker() as worker, worker.begin():
        assert await reports_repo.try_lock_run(worker, uuid.UUID(response.json()["id"]))


# ---------------------------------------------------------------------------- list / detail


async def test_list_is_the_users_reports_newest_first(
    api: Api, engine: Engine, local_user: uuid.UUID, other_user: uuid.UUID
) -> None:
    older = _report(engine, local_user, ReportStatus.done, topic="Older")
    newer = _report(engine, local_user, ReportStatus.queued, topic="Newer")
    _report(engine, other_user, ReportStatus.done, topic="Not mine")
    with engine.begin() as conn:
        conn.execute(
            update(Report)
            .where(Report.id == older)
            .values(created_at=datetime.now(UTC) - timedelta(hours=1))
        )

    response = await api.client.get("/api/reports")

    assert response.status_code == 200
    assert [(r["id"], r["topic"]) for r in response.json()] == [
        (str(newer), "Newer"),
        (str(older), "Older"),
    ]


def _claim(
    section_id: uuid.UUID,
    version: int,
    sentence: str,
    source_id: uuid.UUID,
    verdict: ClaimVerdict = ClaimVerdict.supported,
    note: str | None = None,
) -> dict[str, Any]:
    return {
        "section_id": section_id,
        "section_version": version,
        "sentence": sentence,
        "source_id": source_id,
        "verdict": verdict,
        "note": note,
    }


def _assembled_report(engine: Engine, user_id: uuid.UUID, status: ReportStatus) -> dict[str, Any]:
    """Two sections (inserted out of order), S1, S2 and S10 cited, one unlabelled source, claims
    of an old and the current version."""
    with engine.begin() as conn:
        report_id = add_report(conn, user_id, status=status)
        second = add_section(
            conn, report_id, 1, content="Costs vary. [10] Tariffs matter. [1]", version=2
        )
        first = add_section(conn, report_id, 0, content="Works below freezing. [2]")
        s1 = add_source(conn, report_id, label="S1")
        s2 = add_source(conn, report_id, label="S2")
        s10 = add_source(conn, report_id, label="S10")
        add_source(conn, report_id, label=None)  # stored, never cited: not listed
        add_source(conn, report_id, label=None, fetched_ok=False)  # failed fetch: never listed
        conn.execute(
            insert(SectionSource),
            [
                {"section_id": second, "source_id": s10},
                {"section_id": second, "source_id": s1},
                {"section_id": first, "source_id": s2},
            ],
        )
        conn.execute(
            insert(Claim),
            [  # one column set for every row (a multi-row insert takes the first row's keys)
                _claim(second, 1, "Old claim.", s1),
                _claim(second, 2, "Tariffs matter.", s1, ClaimVerdict.unverified),
                _claim(second, 2, "Costs vary.", s10, ClaimVerdict.supported, "ok"),
                _claim(first, 1, "Works below freezing.", s2),
            ],
        )
        conn.execute(
            insert(SectionVersion),
            [
                {"section_id": second, "version": 2, "content": "v2", "change_request": "More"},
                {"section_id": second, "version": 1, "content": "v1", "change_request": None},
            ],
        )
    return {"id": report_id, "first": first, "second": second, "sources": (s1, s2, s10)}


async def test_detail_has_sections_in_order_with_current_claims_and_cited_sources(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.done)

    response = await api.client.get(f"/api/reports/{report['id']}")

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["kb_ingested"], body["clarification"], body["outline"]) == (
        "done",
        False,
        None,
        None,
    )
    first, second = body["sections"]
    assert (first["id"], first["position"], first["source_labels"]) == (
        str(report["first"]),
        0,
        ["S2"],
    )
    assert (second["id"], second["version"], second["status"]) == (
        str(report["second"]),
        2,
        "pending",
    )
    assert second["source_labels"] == ["S1", "S10"]  # by number, not text
    # Current version only, in the order the sentences appear.
    assert [
        (c["sentence"], c["source_label"], c["verdict"], c["note"]) for c in second["claims"]
    ] == [
        ("Costs vary.", "S10", "supported", "ok"),
        ("Tariffs matter.", "S1", "unverified", None),
    ]
    assert [s["label"] for s in body["sources"]] == ["S1", "S2", "S10"]
    assert set(body["sources"][0]) == {"id", "label", "url", "domain", "title"}


async def test_detail_shows_the_outline_awaiting_approval(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_outline)
    section_id = uuid.uuid4()
    planned = research.Outline(
        sections=[
            research.OutlineSection(
                id=section_id.hex, title="Performance", subtopics=["cold"], queries=["q1"]
            )
        ]
    )
    await _save_checkpoint(
        api, _thread(engine, report_id), {"outline": planned, "clarification": None}
    )

    body = (await api.client.get(f"/api/reports/{report_id}")).json()

    assert body["outline"] == {
        "sections": [
            {
                "id": str(section_id),
                "title": "Performance",
                "subtopics": ["cold"],
                "queries": ["q1"],
            }
        ]
    }
    assert body["clarification"] is None
    await api.app.state.checkpointer.adelete_thread(_thread(engine, report_id))


@pytest.mark.parametrize(
    ("status", "expected"),
    [(ReportStatus.awaiting_feedback, "Which section?"), (ReportStatus.revising, None)],
)
async def test_detail_shows_the_clarification_only_while_awaiting_feedback(
    api: Api, engine: Engine, local_user: uuid.UUID, status: ReportStatus, expected: str | None
) -> None:
    report_id = _report(engine, local_user, status)
    thread = _thread(engine, report_id)
    await _save_checkpoint(api, thread, {"clarification": "Which section?"})

    body = (await api.client.get(f"/api/reports/{report_id}")).json()

    assert (body["clarification"], body["outline"]) == (expected, None)
    await api.app.state.checkpointer.adelete_thread(thread)


async def test_detail_of_a_paused_report_without_a_checkpoint(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_outline)
    body = (await api.client.get(f"/api/reports/{report_id}")).json()
    assert (body["outline"], body["clarification"], body["sections"]) == (None, None, [])


async def test_section_versions_oldest_first(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.done)

    response = await api.client.get(
        f"/api/reports/{report['id']}/sections/{report['second']}/versions"
    )

    assert response.status_code == 200
    assert [(v["version"], v["content"], v["change_request"]) for v in response.json()] == [
        (1, "v1", None),
        (2, "v2", "More"),
    ]
    assert set(response.json()[0]) == {"version", "content", "change_request", "created_at"}


# ------------------------------------------------------------------------------- not found


def _endpoints(report_id: uuid.UUID, section_id: uuid.UUID) -> list[tuple[str, str, Any]]:
    base = f"/api/reports/{report_id}"
    return [
        ("GET", base, None),
        ("DELETE", base, None),
        ("GET", f"{base}/sections/{section_id}/versions", None),
        ("POST", f"{base}/outline", _outline(None)),
        ("POST", f"{base}/feedback", {"message": "More detail"}),
        ("POST", f"{base}/finalize", None),
        ("POST", f"{base}/retry", None),
    ]


async def test_unknown_or_another_users_report_is_404_everywhere(
    api: Api, engine: Engine, local_user: uuid.UUID, other_user: uuid.UUID
) -> None:
    theirs = _assembled_report(engine, other_user, ReportStatus.awaiting_feedback)
    mine = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    cases = [
        *_endpoints(uuid.uuid4(), uuid.uuid4()),
        *_endpoints(theirs["id"], theirs["first"]),
        # A section of another report (of mine or theirs) under my report.
        ("GET", f"/api/reports/{mine['id']}/sections/{theirs['first']}/versions", None),
        ("GET", f"/api/reports/{mine['id']}/sections/{uuid.uuid4()}/versions", None),
        (
            "POST",
            f"/api/reports/{mine['id']}/feedback",
            {"message": "x", "section_id": str(theirs["first"])},
        ),
    ]
    for method, url, body in cases:
        response = await api.client.request(method, url, json=body)
        assert response.status_code == 404, (method, url)
        assert response.json()["error"] == "Not found"

    assert api.queue.jobs == []
    assert _status(engine, theirs["id"]) == ReportStatus.awaiting_feedback
    assert _status(engine, mine["id"]) == ReportStatus.awaiting_feedback
    assert _row(engine, Report, Report.id == theirs["id"]) is not None  # not deleted
    with engine.connect() as conn:
        statuses = conn.scalars(select(Section.status).where(Section.report_id == mine["id"])).all()
        rounds = conn.scalar(select(Report.feedback_rounds).where(Report.id == mine["id"]))
    assert set(statuses) == {SectionStatus.pending}
    assert rounds == 0


# ---------------------------------------------------------------------------------- delete


async def test_delete_removes_rows_chunks_and_checkpoint_threads(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.done)
    kept = _assembled_report(engine, local_user, ReportStatus.done)
    chat_thread = uuid.uuid4().hex
    with engine.begin() as conn:
        for r in (report, kept):
            conn.execute(
                insert(KbChunk).values(
                    report_id=r["id"], section_id=r["first"], content="c", embedding=[0.1] * 384
                )
            )
            conn.execute(insert(RunEvent).values(report_id=r["id"], type="status", payload={}))
        chat_id = conn.execute(
            insert(ChatSession)
            .values(report_id=report["id"], user_id=local_user, thread_id=chat_thread)
            .returning(ChatSession.id)
        ).scalar_one()
    threads = [_thread(engine, report["id"]), chat_thread, _thread(engine, kept["id"])]
    for thread in threads:
        await _save_checkpoint(api, thread, {"clarification": None})
    assert all([await _checkpoint_rows(engine, t) for t in threads])

    response = await api.client.delete(f"/api/reports/{report['id']}")

    assert response.status_code == 204
    assert response.content == b""
    for model in (Report, Section, Source, KbChunk, RunEvent, ChatSession):
        column = model.id if model is Report else model.report_id
        assert _row(engine, model, column == report["id"]) is None, model.__name__
        assert _row(engine, model, column == kept["id"]) is not None or model is ChatSession
    assert _row(engine, Claim, Claim.section_id == report["first"]) is None
    assert await _checkpoint_rows(engine, threads[0]) == 0
    assert await _checkpoint_rows(engine, threads[1]) == 0
    assert await _checkpoint_rows(engine, threads[2]) > 0  # another report's thread is kept
    await api.app.state.checkpointer.adelete_thread(threads[2])
    # The chat's answering lock, held until the commit, was released.
    assert await api.app.state.redis.exists(f"chat:{chat_id}:answering") == 0


@pytest.mark.parametrize("busy", ["run", "chat"])
async def test_delete_while_a_job_runs_or_a_chat_answers_is_409(
    api: Api, engine: Engine, local_user: uuid.UUID, busy: str
) -> None:
    report_id = _report(engine, local_user, ReportStatus.done)
    with engine.begin() as conn:
        chat_id = conn.execute(
            insert(ChatSession)
            .values(report_id=report_id, user_id=local_user, thread_id=uuid.uuid4().hex)
            .returning(ChatSession.id)
        ).scalar_one()
    lock = f"chat:{chat_id}:answering"
    redis = api.app.state.redis
    async with api.app.state.sessionmaker() as worker, worker.begin():
        if busy == "run":
            assert await reports_repo.try_lock_run(worker, report_id)  # the worker's run lock
        else:
            await redis.set(lock, "a-question-being-answered", ex=60)  # the chat API's lock
        response = await api.client.delete(f"/api/reports/{report_id}")
    if busy == "chat":
        assert await redis.get(lock) == b"a-question-being-answered"  # not released by delete
        await redis.delete(lock)
    assert response.status_code == 409
    assert response.json()["error"] == (
        "The report is busy with another change."
        if busy == "run"
        else "This chat is still answering the previous question."
    )
    assert _row(engine, Report, Report.id == report_id) is not None
    assert _row(engine, ChatSession, ChatSession.id == chat_id) is not None


# --------------------------------------------------------------------------------- outline


async def test_outline_approval_sets_researching_and_queues_the_resume(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_outline)
    kept = uuid.uuid4()
    planned = research.Outline(
        sections=[research.OutlineSection(id=kept.hex, title="P", subtopics=[], queries=["q"])]
    )
    thread = _thread(engine, report_id)
    await _save_checkpoint(api, thread, {"outline": planned})
    with engine.begin() as conn:  # a row id the client must not be able to reuse
        foreign = add_section(conn, add_report(conn, local_user))

    response = await api.client.post(
        f"/api/reports/{report_id}/outline", json=_outline(kept, None, foreign)
    )
    await api.app.state.checkpointer.adelete_thread(thread)

    assert response.status_code == 202
    assert _status(engine, report_id) == ReportStatus.researching
    (job,) = api.queue.jobs
    args = _resume_args(job)
    assert (args["report_id"], args["user_id"], args["pause"]) == (
        str(report_id),
        str(LOCAL_USER_ID),
        "outline",
    )
    # The graph's form: titles trimmed, ids as hex. A planned section keeps its id; an added
    # one gets a fresh id, also when the client sent an id that isn't in the planned outline.
    value = research.Outline.model_validate(args["value"])
    assert [s.title for s in value.sections] == ["Part 0", "Part 1", "Part 2"]
    ids = [uuid.UUID(hex=s.id) for s in value.sections]
    assert ids[0] == kept
    assert len(set(ids)) == 3
    assert foreign not in ids


async def test_repeated_outline_approval_queues_one_job(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_outline)
    url = f"/api/reports/{report_id}/outline"

    sequential = [await api.client.post(url, json=_outline(None)) for _ in range(2)]
    assert [r.status_code for r in sequential] == [202, 409]

    # A second approval arriving while the first is still in its transaction (sent from inside
    # the first one's enqueue) waits on the report's row lock, then sees the new status.
    other = _report(engine, local_user, ReportStatus.awaiting_outline)
    other_url = f"/api/reports/{other}/outline"
    overlapping: dict[str, Any] = {}

    async def second_approval(function: str, args: tuple[Any, ...]) -> None:
        api.queue.before = None
        overlapping["task"] = asyncio.create_task(api.client.post(other_url, json=_outline(None)))
        done, _ = await asyncio.wait({overlapping["task"]}, timeout=0.3)
        overlapping["waited"] = not done

    api.queue.before = second_approval
    first = await api.client.post(other_url, json=_outline(None))
    second = await overlapping["task"]

    assert overlapping["waited"]
    assert (first.status_code, second.status_code) == (202, 409)
    assert [_resume_args(j)["report_id"] for j in api.queue.jobs] == [str(report_id), str(other)]


@pytest.mark.parametrize(
    "outline",
    [
        {"sections": []},
        _outline(*[None] * 9),
        {"sections": [{"title": "   ", "subtopics": []}]},
        {"sections": [{"title": "Ok", "subtopics": [" "]}]},
        _outline(uuid.UUID(int=1), uuid.UUID(int=1)),  # duplicate ids
        {"sections": [{"id": "section-1", "title": "Ok"}]},  # not a uuid
        {"sections": [{"title": "Ok", "queries": ["q"] * 11}]},
    ],
)
async def test_invalid_outline_is_422_and_changes_nothing(
    api: Api, engine: Engine, local_user: uuid.UUID, outline: dict
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_outline)
    response = await api.client.post(f"/api/reports/{report_id}/outline", json=outline)
    assert response.status_code == 422
    assert _status(engine, report_id) == ReportStatus.awaiting_outline
    assert api.queue.jobs == []


# -------------------------------------------------------------------------------- feedback


async def test_section_feedback_marks_only_that_section_and_queues_the_resume(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    before = (await api.client.get(f"/api/reports/{report['id']}")).json()

    response = await api.client.post(
        f"/api/reports/{report['id']}/feedback",
        json={"message": "  More on costs  ", "section_id": str(report["second"])},
    )

    assert response.status_code == 202
    after = (await api.client.get(f"/api/reports/{report['id']}")).json()
    assert after["status"] == "revising"
    assert after["updated_at"] > before["updated_at"]
    statuses = {s["id"]: s["status"] for s in after["sections"]}
    assert statuses == {str(report["first"]): "pending", str(report["second"]): "drafting"}
    assert after["sections"][0] == before["sections"][0]  # the other section is untouched
    (job,) = api.queue.jobs
    args = _resume_args(job)
    assert (args["pause"], args["value"]) == (
        "feedback",
        {"message": "More on costs", "section_id": report["second"].hex},
    )
    assert _row(engine, Report, Report.id == report["id"]).feedback_rounds == 1


async def test_report_wide_feedback_leaves_sections_alone(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)

    response = await api.client.post(
        f"/api/reports/{report['id']}/feedback", json={"message": "Shorter, please"}
    )

    assert response.status_code == 202
    assert _status(engine, report["id"]) == ReportStatus.revising
    with engine.connect() as conn:
        statuses = conn.scalars(select(Section.status).where(Section.report_id == report["id"]))
        assert set(statuses) == {SectionStatus.pending}
    assert _resume_args(api.queue.jobs[0])["value"] == {"message": "Shorter, please"}


async def test_feedback_over_the_reports_cap_is_429_without_reset(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    with engine.begin() as conn:
        conn.execute(
            update(Report)
            .where(Report.id == report["id"])
            .values(feedback_rounds=FEEDBACK_PER_REPORT)
        )

    response = await api.client.post(
        f"/api/reports/{report['id']}/feedback",
        json={"message": "More", "section_id": str(report["first"])},
    )

    assert response.status_code == 429
    assert response.json()["reset_at"] is None
    assert "Retry-After" not in response.headers
    assert _status(engine, report["id"]) == ReportStatus.awaiting_feedback
    assert _row(engine, Section, Section.id == report["first"]).status == SectionStatus.pending
    assert api.queue.jobs == []


async def test_feedback_enqueue_failure_gives_the_round_back(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    api.queue.fail = True

    response = await api.client.post(
        f"/api/reports/{report['id']}/feedback",
        json={"message": "More", "section_id": str(report["first"])},
    )

    assert response.status_code == 503
    row = _row(engine, Report, Report.id == report["id"])
    assert (row.status, row.feedback_rounds) == (ReportStatus.awaiting_feedback, 0)
    assert _row(engine, Section, Section.id == report["first"]).status == SectionStatus.pending


@pytest.mark.parametrize("message", ["", "    ", "x" * 2001])
async def test_feedback_message_is_validated(
    api: Api, engine: Engine, local_user: uuid.UUID, message: str
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    response = await api.client.post(
        f"/api/reports/{report['id']}/feedback", json={"message": message}
    )
    assert response.status_code == 422
    assert api.queue.jobs == []


# ------------------------------------------------------------------- finalize / retry


async def test_finalize_keeps_awaiting_feedback_and_queues_done(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.awaiting_feedback)

    response = await api.client.post(f"/api/reports/{report_id}/finalize")

    assert response.status_code == 202
    assert _status(engine, report_id) == ReportStatus.awaiting_feedback
    args = _resume_args(api.queue.jobs[0])
    assert (args["pause"], args["value"]) == ("feedback", {"action": "done"})


async def test_retry_queues_a_resume_without_a_pause(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report_id = _report(engine, local_user, ReportStatus.failed)

    first = await api.client.post(f"/api/reports/{report_id}/retry")
    second = await api.client.post(f"/api/reports/{report_id}/retry")

    assert (first.status_code, second.status_code) == (202, 202)
    assert _status(engine, report_id) == ReportStatus.failed  # the worker moves it on
    keys = []
    for job in api.queue.jobs:
        args = _resume_args(job)
        assert (args["pause"], args["value"]) == (None, None)
        keys.append(args["key"])
    assert len(set(keys)) == 2  # a fresh idempotency key per accepted request


# ------------------------------------------------------------------------------ wrong state


WRONG_STATES = {
    "outline": [s for s in ReportStatus if s != ReportStatus.awaiting_outline],
    "feedback": [s for s in ReportStatus if s != ReportStatus.awaiting_feedback],
    "finalize": [s for s in ReportStatus if s != ReportStatus.awaiting_feedback],
    "retry": [s for s in ReportStatus if s != ReportStatus.failed],
}
BODIES = {
    "outline": _outline(None),
    "feedback": {"message": "More"},
    "finalize": None,
    "retry": None,
}


@pytest.mark.parametrize("action", list(WRONG_STATES))
async def test_wrong_state_is_409_and_changes_nothing(
    api: Api, engine: Engine, local_user: uuid.UUID, action: str
) -> None:
    for status in WRONG_STATES[action]:
        report = _assembled_report(engine, local_user, status)
        body = BODIES[action]
        if action == "feedback":
            body = {**body, "section_id": str(report["first"])}

        response = await api.client.post(f"/api/reports/{report['id']}/{action}", json=body)

        assert response.status_code == 409, status
        assert set(response.json()) == {"error", "request_id"}
        row = _row(engine, Report, Report.id == report["id"])
        assert (row.status, row.feedback_rounds) == (status, 0)
        assert _row(engine, Section, Section.id == report["first"]).status == SectionStatus.pending
    assert api.queue.jobs == []


async def test_feedback_after_an_accepted_one_is_409(
    api: Api, engine: Engine, local_user: uuid.UUID
) -> None:
    report = _assembled_report(engine, local_user, ReportStatus.awaiting_feedback)
    url = f"/api/reports/{report['id']}"

    accepted = await api.client.post(f"{url}/feedback", json={"message": "More"})
    again = await api.client.post(f"{url}/feedback", json={"message": "More"})
    finalize = await api.client.post(f"{url}/finalize")

    assert [r.status_code for r in (accepted, again, finalize)] == [202, 409, 409]
    assert len(api.queue.jobs) == 1


# ----------------------------------------------------------------------------- quota / queue


async def test_quota_counts_todays_reports(api: Api) -> None:
    empty = (await api.client.get("/api/quota")).json()
    await api.client.post("/api/reports", json={"topic": "Heat pumps"})
    used = (await api.client.get("/api/quota")).json()

    assert (empty["reports_used"], empty["reports_per_day"]) == (0, REPORTS_PER_DAY)
    assert datetime.fromisoformat(empty["reset_at"]) == next_reset()
    assert used["reports_used"] == 1


async def test_arq_queue_enqueues_by_name_with_the_args(redis_url: str) -> None:
    redis = Redis.from_url(redis_url)
    queue_name = f"test:{uuid.uuid4().hex}"
    job_id = f"resume:test:{uuid.uuid4().hex}"
    arq = ArqRedis(connection_pool=redis.connection_pool, default_queue_name=queue_name)
    queue = ArqJobQueue(arq)
    try:
        for _ in range(2):  # the same job id twice: queued once
            await queue.enqueue(RESUME_REPORT, "r", "u", "k", None, None, job_id=job_id)
        jobs = await arq.queued_jobs(queue_name=queue_name)
        assert [(j.function, j.args) for j in jobs] == [
            (RESUME_REPORT, ("r", "u", "k", None, None))
        ]
        assert await Job(job_id, arq, _queue_name=queue_name).status() == JobStatus.queued
    finally:
        keys = [k async for k in redis.scan_iter(f"*{queue_name}*")]
        keys += [k async for k in redis.scan_iter(f"*{job_id}*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
