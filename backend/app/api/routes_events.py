"""Run progress over Server-Sent Events (RP-19).

`GET /api/reports/{report_id}/events` replays the report's events after the last one the client
saw, then streams new ones live. Wire format (what `web/src/hooks/useRunEvents.ts` reads): one
message per `run_events` row, with `id` = the row id, `event` = its type and `data` = its payload
as JSON. FastAPI's SSE support sends a `: ping` comment after 15 s without an event, which keeps
proxies from closing an idle stream.

The client says where to resume with the `Last-Event-ID` header (sent by the browser when it
reconnects by itself) or `?last_event_id=` (used by the web app when it reopens the stream). Both
mean "already seen", so the larger one wins.

Before the stream starts: an unknown report or another user's report is a 404 (Contract 3), and
Redis being unavailable is a 503, both with the usual error body. If Redis fails mid-stream the
stream ends and the browser reconnects.
"""

import logging
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.exceptions import RedisError

from app.db.repositories import usage
from app.deps import current_user_id
from app.events.bus import Subscription
from app.quota import ReportNotFound

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/reports", tags=["events"])

UserId = Annotated[uuid.UUID, Depends(current_user_id)]
_MAX_EVENT_ID = 2**63 - 1  # run_events.id is a bigint


async def owned_report_id(report_id: uuid.UUID, request: Request, user_id: UserId) -> uuid.UUID:
    """The report id, if the report is the user's; otherwise ReportNotFound (a 404).

    Uses its own short session, so the stream doesn't hold a database connection."""
    async with request.app.state.sessionmaker() as session:
        if not await usage.report_exists_for_user(session, user_id, report_id):
            raise ReportNotFound(report_id)
    return report_id


async def report_subscription(
    request: Request, report_id: Annotated[uuid.UUID, Depends(owned_report_id)]
) -> AsyncIterator[Subscription]:
    """The Redis subscription for the stream, opened before the response starts so a Redis
    outage is a 503 rather than an empty 200. Closed when the stream ends."""
    subscribed = False
    try:
        async with request.app.state.events.subscribe(report_id) as subscription:
            subscribed = True
            yield subscription
    except (RedisError, TimeoutError) as exc:
        if subscribed:
            raise
        logger.warning("Progress stream unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Progress stream unavailable") from None


@router.get(
    "/{report_id}/events",
    response_class=EventSourceResponse,
    responses={503: {"description": "Redis is unavailable"}},
)
async def report_events(
    subscription: Annotated[Subscription, Depends(report_subscription)],
    user_id: UserId,
    last_event_id_header: Annotated[
        int | None, Header(alias="Last-Event-ID", ge=0, le=_MAX_EVENT_ID)
    ] = None,
    last_event_id: Annotated[int | None, Query(ge=0, le=_MAX_EVENT_ID)] = None,
) -> AsyncIterable[ServerSentEvent]:
    """Progress events for one report: the ones after the last seen id, then live ones."""
    after = max(last_event_id_header or 0, last_event_id or 0)
    try:
        async for event in subscription.events(user_id, after):
            yield ServerSentEvent(id=str(event.id), event=event.type, data=event.payload)
    except RedisError as exc:
        logger.warning("Progress stream ended: Redis failed (%s)", type(exc).__name__)
