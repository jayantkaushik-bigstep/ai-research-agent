"""Run events (RP-19): the progress log that SSE replays from.

`run_events.id` is the SSE event id, so a client that reconnects with `Last-Event-ID` gets every
event with a larger id. That only works if, for one report, ids become visible in id order. Two
concurrent inserts could otherwise commit out of order (id 11 visible before id 10), and a client
that had already seen 11 would never get 10. `add` therefore takes a per-report advisory lock that
is held until the transaction ends, so inserts for one report are serialized and commit in id
order. Inserts for different reports don't wait on each other (except on a rare hash collision).
"""

import uuid
from typing import Any

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Report, RunEvent

# First key of the two-key advisory lock, so these locks can't collide with other lock users.
_LOCK_NAMESPACE = 0x52455645  # "REVE"


def _lock_key(report_id: uuid.UUID) -> int:
    return int.from_bytes(report_id.bytes[:4], "big", signed=True)


async def add(
    session: AsyncSession, report_id: uuid.UUID, type_: str, payload: dict[str, Any]
) -> int:
    """Insert one event and return its id. The caller must commit soon: until then, later events
    for the same report wait on the lock."""
    await session.execute(select(func.pg_advisory_xact_lock(_LOCK_NAMESPACE, _lock_key(report_id))))
    stmt = (
        insert(RunEvent)
        .values(report_id=report_id, type=type_, payload=payload)
        .returning(RunEvent.id)
    )
    return (await session.execute(stmt)).scalar_one()


async def list_after(
    session: AsyncSession,
    user_id: uuid.UUID,
    report_id: uuid.UUID,
    after_id: int,
    limit: int,
) -> list[RunEvent]:
    """The user's events for the report with `id > after_id`, oldest first, at most `limit`.

    Empty for another user's report."""
    stmt = (
        select(RunEvent)
        .join(Report, Report.id == RunEvent.report_id)
        .where(
            RunEvent.report_id == report_id,
            Report.user_id == user_id,
            RunEvent.id > after_id,
        )
        .order_by(RunEvent.id)
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())
