"""Quotas (RP-18): per-user daily caps, a per-report feedback cap and a global LLM budget.

Checked **before** work is enqueued, so abuse is refused up front instead of failing halfway
(`.claude/rules/security.md`, "Quotas before work"). Days are UTC.

- `consume(session, user_id, "reports" | "chat_msgs" | "analyses")`: atomically counts one use
  against `REPORTS_PER_DAY` / `CHAT_MSGS_PER_DAY` / `ANALYSES_PER_DAY`; raises `QuotaExceeded`
  (reset at next UTC midnight).
- `consume_feedback_round(session, user_id, report_id)`: counts one feedback round against
  `FEEDBACK_PER_REPORT`; raises `QuotaExceeded` (no reset) or `ReportNotFound` (also for another
  user's report, so its existence isn't revealed).
- `reports_today(session, user_id)`: today's report count, the cap and the reset time (read only).
- `check_llm_budget(session)`: raises `QuotaExceeded` when today's LLM calls across all users
  reached `LLM_CALLS_PER_DAY`. `record_llm_calls()` is how the worker adds to that total.

Callers own the transaction: commit after the work is enqueued, or roll back to give the use
back. Keep that transaction short: a counted (or refused) use row-locks the user's `usage` row
until commit or rollback, so roll back straight away on `QuotaExceeded`, and have the worker call
`record_llm_calls()` in its own short transaction, not inside a long run. The API turns
`QuotaExceeded` into a 429 with `reset_at` and `Retry-After`, and `ReportNotFound` into a 404
(app.main).
"""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.repositories import usage

DailyKind = Literal["reports", "chat_msgs", "analyses"]
QuotaKind = Literal["reports", "chat_msgs", "analyses", "feedback", "llm_budget"]

_MESSAGES: dict[str, str] = {
    "reports": "Daily report limit reached",
    "chat_msgs": "Daily chat message limit reached",
    "analyses": "Daily analysis limit reached",
    "feedback": "Feedback limit for this report reached",
    "llm_budget": "The service has reached today's usage budget",
}


class QuotaExceeded(Exception):
    def __init__(self, kind: QuotaKind, limit: int, reset_at: datetime | None) -> None:
        self.kind = kind
        self.limit = limit
        self.reset_at = reset_at
        super().__init__(_MESSAGES[kind])

    @property
    def message(self) -> str:
        return _MESSAGES[self.kind]


class ReportNotFound(LookupError):
    """The report doesn't exist or belongs to another user (both are a 404)."""


def _now(now: datetime | None) -> datetime:
    """`now` in UTC. Naive datetimes are refused: they'd be read as the host's local time."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("Pass a timezone-aware datetime (UTC); naive times are ambiguous")
    return now.astimezone(UTC)


def utc_day(now: datetime | None = None) -> date:
    return _now(now).date()


def next_reset(now: datetime | None = None) -> datetime:
    """The next UTC midnight, when daily caps start over."""
    return datetime.combine(utc_day(now) + timedelta(days=1), time.min, tzinfo=UTC)


async def consume(
    session: AsyncSession,
    user_id: uuid.UUID,
    kind: DailyKind,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> int:
    """Count one use for today. Returns the new count; raises QuotaExceeded at the cap."""
    s = settings or get_settings()
    now = _now(now)  # one clock reading, so the day and the reset time can't disagree
    cap = {
        "reports": s.reports_per_day,
        "chat_msgs": s.chat_msgs_per_day,
        "analyses": s.analyses_per_day,
    }[kind]
    used = await usage.increment_daily_capped(session, user_id, utc_day(now), kind, cap)
    if used is None:
        raise QuotaExceeded(kind, cap, next_reset(now))
    return used


async def reports_today(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> tuple[int, int, datetime]:
    """(reports created today, the daily cap, when it resets) for the dashboard."""
    s = settings or get_settings()
    now = _now(now)
    used = await usage.daily_count(session, user_id, utc_day(now), "reports")
    return used, s.reports_per_day, next_reset(now)


async def consume_feedback_round(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    *,
    settings: Settings | None = None,
) -> int:
    """Count one feedback round on the user's report. Returns the new count."""
    cap = (settings or get_settings()).feedback_per_report
    used = await usage.increment_feedback_rounds_capped(session, user_id, report_id, cap)
    if used is not None:
        return used
    if not await usage.report_exists_for_user(session, user_id, report_id):
        raise ReportNotFound(report_id)
    raise QuotaExceeded("feedback", cap, None)


async def check_llm_budget(
    session: AsyncSession, *, settings: Settings | None = None, now: datetime | None = None
) -> None:
    """Raise QuotaExceeded if today's LLM calls across all users reached the global budget.

    A gate before enqueueing work, not a hard limit on calls already running.
    """
    budget = (settings or get_settings()).llm_calls_per_day
    if budget is None:
        return
    now = _now(now)
    if await usage.total_llm_calls(session, utc_day(now)) >= budget:
        raise QuotaExceeded("llm_budget", budget, next_reset(now))


async def record_llm_calls(
    session: AsyncSession, user_id: uuid.UUID, calls: int, *, now: datetime | None = None
) -> None:
    """Add LLM calls made for this user today (the worker calls this as a run progresses)."""
    if calls > 0:
        await usage.add_llm_calls(session, user_id, utc_day(now), calls)
