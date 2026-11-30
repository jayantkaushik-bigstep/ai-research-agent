"""Usage counters (RP-18). Each write is a single atomic statement, so concurrent requests can
never push a counter past its cap: Postgres locks the row for the conditional update, and a
request that would exceed the cap updates nothing and gets no row back.
"""

import uuid
from datetime import date
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Report, Usage

DailyCounter = Literal["reports", "chat_msgs", "analyses"]


async def increment_daily_capped(
    session: AsyncSession,
    user_id: uuid.UUID,
    day: date,
    counter: DailyCounter,
    cap: int,
) -> int | None:
    """Add one to the user's counter for `day` unless that would exceed `cap`.

    Returns the new value, or None when the cap is reached (nothing is changed).
    """
    if cap < 1:
        return None
    column = Usage.__table__.c[counter]
    stmt = (
        insert(Usage)
        .values(user_id=user_id, day=day, **{counter: 1})
        .on_conflict_do_update(
            index_elements=[Usage.user_id, Usage.day],
            set_={counter: column + 1},
            where=column + 1 <= cap,
        )
        .returning(column)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def daily_count(
    session: AsyncSession, user_id: uuid.UUID, day: date, counter: DailyCounter
) -> int:
    """The user's counter for `day` (0 when nothing was counted yet)."""
    column = Usage.__table__.c[counter]
    stmt = select(column).where(Usage.user_id == user_id, Usage.day == day)
    return (await session.execute(stmt)).scalar_one_or_none() or 0


async def increment_feedback_rounds_capped(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID, cap: int
) -> int | None:
    """Count one feedback round on the user's own report unless the cap is reached.

    Returns the new value, or None when the report isn't this user's or the cap is reached
    (use `report_exists_for_user` to tell those apart).
    """
    stmt = (
        update(Report)
        .where(Report.id == report_id, Report.user_id == user_id, Report.feedback_rounds < cap)
        .values(feedback_rounds=Report.feedback_rounds + 1)
        .returning(Report.feedback_rounds)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def report_exists_for_user(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> bool:
    stmt = select(Report.id).where(Report.id == report_id, Report.user_id == user_id)
    return (await session.execute(stmt)).first() is not None


async def add_llm_calls(session: AsyncSession, user_id: uuid.UUID, day: date, calls: int) -> None:
    stmt = (
        insert(Usage)
        .values(user_id=user_id, day=day, llm_calls=calls)
        .on_conflict_do_update(
            index_elements=[Usage.user_id, Usage.day],
            set_={"llm_calls": Usage.__table__.c.llm_calls + calls},
        )
    )
    await session.execute(stmt)


async def total_llm_calls(session: AsyncSession, day: date) -> int:
    """LLM calls by all users on `day` (feeds the global budget check)."""
    stmt = select(func.coalesce(func.sum(Usage.llm_calls), 0)).where(Usage.day == day)
    return int((await session.execute(stmt)).scalar_one())
