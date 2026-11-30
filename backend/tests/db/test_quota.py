"""Quotas (RP-18) against the real test Postgres: atomic caps, UTC days, concurrency."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, delete, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import quota
from app.config import Settings
from app.db.models import PipelineVersion, Report, Usage, User
from app.quota import QuotaExceeded, ReportNotFound

NOON = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
LATE = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
NEXT_DAY = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
MIDNIGHT_AFTER_NOON = datetime(2026, 12, 1, tzinfo=UTC)


def make(**caps: int) -> Settings:
    return Settings(_env_file=None, **caps)


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    """Async sessions on the migrated test database (`engine` runs the migrations)."""
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


async def _new_user(sessions: async_sessionmaker) -> uuid.UUID:
    async with sessions() as s:
        user_id = await s.scalar(
            insert(User)
            .values(email=f"quota-{uuid.uuid4().hex[:8]}@example.test", password_hash="x")
            .returning(User.id)
        )
        await s.commit()
    return user_id


@pytest.fixture
async def users(sessions: async_sessionmaker) -> AsyncIterator[list[uuid.UUID]]:
    """Two committed users, removed (with everything under them) afterwards."""
    ids = [await _new_user(sessions), await _new_user(sessions)]
    yield ids
    async with sessions() as s:
        await s.execute(delete(User).where(User.id.in_(ids)))
        await s.commit()


async def _new_report(sessions: async_sessionmaker, user_id: uuid.UUID) -> uuid.UUID:
    async with sessions() as s:
        report_id = await s.scalar(
            insert(Report)
            .values(
                user_id=user_id,
                topic="quota test",
                thread_id=uuid.uuid4().hex,
                pipeline_version=PipelineVersion.v2,
            )
            .returning(Report.id)
        )
        await s.commit()
    return report_id


async def _consume(sessions: async_sessionmaker, user_id: uuid.UUID, kind: str, **kw) -> int:
    async with sessions() as s:
        used = await quota.consume(s, user_id, kind, **kw)  # type: ignore[arg-type]
        await s.commit()
        return used


async def _usage(sessions: async_sessionmaker, user_id: uuid.UUID) -> list[tuple]:
    async with sessions() as s:
        rows = await s.execute(
            select(Usage.day, Usage.reports, Usage.chat_msgs, Usage.llm_calls)
            .where(Usage.user_id == user_id)
            .order_by(Usage.day)
        )
        return [tuple(r) for r in rows]


# ---------------------------------------------------------------- daily caps


async def test_daily_cap_is_enforced_with_reset_at_next_utc_midnight(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    user = users[0]
    s = make(reports_per_day=2)
    assert await _consume(sessions, user, "reports", settings=s, now=NOON) == 1
    assert await _consume(sessions, user, "reports", settings=s, now=NOON) == 2
    with pytest.raises(QuotaExceeded) as exc:
        await _consume(sessions, user, "reports", settings=s, now=NOON)
    assert (exc.value.kind, exc.value.limit, exc.value.reset_at) == (
        "reports",
        2,
        MIDNIGHT_AFTER_NOON,
    )
    assert exc.value.message == "Daily report limit reached"
    assert await _usage(sessions, user) == [(NOON.date(), 2, 0, 0)]  # refused use not counted


async def test_new_utc_day_starts_over(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    user = users[0]
    s = make(chat_msgs_per_day=1)
    await _consume(sessions, user, "chat_msgs", settings=s, now=LATE)
    with pytest.raises(QuotaExceeded):
        await _consume(sessions, user, "chat_msgs", settings=s, now=LATE)
    assert await _consume(sessions, user, "chat_msgs", settings=s, now=NEXT_DAY) == 1
    # an IST-style offset is converted to UTC, so 02:00 +05:30 still counts as the earlier UTC day
    ist = datetime.fromisoformat("2026-12-01T02:00:00+05:30")
    with pytest.raises(QuotaExceeded):
        await _consume(sessions, user, "chat_msgs", settings=s, now=ist)


async def test_kinds_and_users_are_counted_separately(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    a, b = users
    s = make(reports_per_day=1, chat_msgs_per_day=1)
    await _consume(sessions, a, "reports", settings=s, now=NOON)
    assert await _consume(sessions, a, "chat_msgs", settings=s, now=NOON) == 1
    assert await _consume(sessions, b, "reports", settings=s, now=NOON) == 1


async def test_concurrent_requests_never_exceed_the_cap(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    user = users[0]
    s = make(reports_per_day=3)
    results = await asyncio.gather(
        *(_consume(sessions, user, "reports", settings=s, now=NOON) for _ in range(10)),
        return_exceptions=True,
    )
    assert sorted(r for r in results if isinstance(r, int)) == [1, 2, 3]
    assert sum(isinstance(r, QuotaExceeded) for r in results) == 7
    assert await _usage(sessions, user) == [(NOON.date(), 3, 0, 0)]


async def test_rolling_back_gives_the_use_back(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    """If enqueueing fails after the quota check, the caller rolls back and nothing is spent."""
    user = users[0]
    s = make(reports_per_day=1)
    async with sessions() as session:
        await quota.consume(session, user, "reports", settings=s, now=NOON)
        await session.rollback()
    assert await _consume(sessions, user, "reports", settings=s, now=NOON) == 1


# ---------------------------------------------------------------- feedback per report


async def _feedback(sessions: async_sessionmaker, user: uuid.UUID, report: uuid.UUID, cap: int):
    async with sessions() as s:
        used = await quota.consume_feedback_round(
            s, user, report, settings=make(feedback_per_report=cap)
        )
        await s.commit()
        return used


async def test_feedback_cap_is_per_report_and_never_resets(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    user = users[0]
    report, other_report = await _new_report(sessions, user), await _new_report(sessions, user)
    assert await _feedback(sessions, user, report, cap=2) == 1
    assert await _feedback(sessions, user, report, cap=2) == 2
    with pytest.raises(QuotaExceeded) as exc:
        await _feedback(sessions, user, report, cap=2)
    assert (exc.value.kind, exc.value.reset_at) == ("feedback", None)
    assert await _feedback(sessions, user, other_report, cap=2) == 1


async def test_feedback_on_someone_elses_or_missing_report_is_not_found(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    owner, intruder = users
    report = await _new_report(sessions, owner)
    with pytest.raises(ReportNotFound):
        await _feedback(sessions, intruder, report, cap=5)
    with pytest.raises(ReportNotFound):
        await _feedback(sessions, owner, uuid.uuid4(), cap=5)
    assert await _feedback(sessions, owner, report, cap=5) == 1  # intruder's try wasn't counted


async def test_concurrent_feedback_never_exceeds_the_cap(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    user = users[0]
    report = await _new_report(sessions, user)
    results = await asyncio.gather(
        *(_feedback(sessions, user, report, cap=2) for _ in range(6)), return_exceptions=True
    )
    assert sorted(r for r in results if isinstance(r, int)) == [1, 2]
    assert sum(isinstance(r, QuotaExceeded) for r in results) == 4


# ---------------------------------------------------------------- global LLM budget


async def test_global_llm_budget_counts_all_users_for_the_day(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    a, b = users
    # Other tests' rows don't exist on this date, so the day's total is just these users.
    day = datetime(2031, 1, 15, 9, 0, tzinfo=UTC)
    budget = make(llm_calls_per_day=5)
    async with sessions() as s:
        await quota.record_llm_calls(s, a, 3, now=day)
        await quota.record_llm_calls(s, b, 1, now=day)
        await quota.record_llm_calls(s, b, 0, now=day)  # no-op
        await quota.record_llm_calls(s, a, 9, now=NOON)  # another day doesn't count
        await s.commit()
        await quota.check_llm_budget(s, settings=budget, now=day)  # 4 of 5: fine
        await quota.record_llm_calls(s, a, 1, now=day)
        await s.commit()
        with pytest.raises(QuotaExceeded) as exc:
            await quota.check_llm_budget(s, settings=budget, now=day)
        assert (exc.value.kind, exc.value.limit) == ("llm_budget", 5)
        await quota.check_llm_budget(s, settings=make(), now=day)  # no budget set: never refuses


async def test_naive_datetimes_are_refused(
    sessions: async_sessionmaker, users: list[uuid.UUID]
) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        await _consume(sessions, users[0], "reports", settings=make(), now=datetime(2026, 12, 1))
