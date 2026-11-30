"""Run event bus (RP-19): how a run reports progress to the browser.

Publishing writes the event to `run_events` (committed on its own short transaction), then sends
its id on the Redis channel `run:{report_id}`. Postgres is the source of truth; the Redis message
only tells listeners there is something new to read.

Listening is two steps. `subscribe()` subscribes to the channel and waits for Redis to confirm,
so a Redis failure surfaces before anything is streamed. `Subscription.events()` then replays
everything after `after_id` from Postgres, waits for a message and reads again after each one.
Because every read is "events with id > the last one sent", a listener never sends an event twice
or out of order, and an event published while the replay runs is not lost (the subscription was
already live). If Redis is briefly unavailable when an event is published, the event is still
stored and listeners read it on their next poll (every `poll_interval_s`) or when they reconnect.

Event types become SSE event names (`status`, `progress`, `failure` for the web, see
`web/src/hooks/useRunEvents.ts`), so they must be short single words. Payloads are shown to the
user and kept for replay: put ids and progress data in them, never secrets, emails or raw web
content.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.repositories import run_events

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 15.0
REPLAY_BATCH = 500
SUBSCRIBE_TIMEOUT_S = 5.0

# Lowercase words with underscores, at most 64 characters (the column size). `error` is refused:
# an SSE event of that name also fires the browser EventSource's "connection dropped" handler.
_EVENT_TYPE = re.compile(r"[a-z][a-z_]{0,63}")
_RESERVED_TYPES = {"error"}


@dataclass(frozen=True)
class StoredEvent:
    id: int
    type: str
    payload: dict[str, Any]


def channel(report_id: uuid.UUID) -> str:
    return f"run:{report_id}"


class EventBus:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], redis: Redis) -> None:
        self._sessionmaker = sessionmaker
        self._redis = redis

    async def publish(
        self, report_id: uuid.UUID, type_: str, payload: dict[str, Any] | None = None
    ) -> int:
        """Store the event and notify listeners. Returns the event id.

        Commits on its own connection, so don't call it while holding a row lock on the report
        in another transaction."""
        if not _EVENT_TYPE.fullmatch(type_) or type_ in _RESERVED_TYPES:
            raise ValueError(f"Invalid run event type: {type_!r}")
        async with self._sessionmaker() as session:
            event_id = await run_events.add(session, report_id, type_, payload or {})
            await session.commit()
        try:
            await self._redis.publish(channel(report_id), str(event_id))
        except RedisError as exc:
            # Stored already; listeners pick it up on their next poll or reconnect.
            logger.warning(
                "Run event not announced on Redis (%s)",
                type(exc).__name__,
                extra={"event_id": event_id},
            )
        return event_id

    @asynccontextmanager
    async def subscribe(self, report_id: uuid.UUID) -> AsyncIterator["Subscription"]:
        """Subscribe to the report's channel. Raises RedisError or TimeoutError when Redis is
        unavailable. The caller checks that the report is the user's first."""
        async with self._redis.pubsub() as pubsub:
            await pubsub.subscribe(channel(report_id))
            # Wait for the confirmation, so nothing published after this returns can be missed.
            async with asyncio.timeout(SUBSCRIBE_TIMEOUT_S):
                await pubsub.get_message(timeout=None)
            yield Subscription(self._sessionmaker, pubsub, report_id)


class Subscription:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        pubsub: PubSub,
        report_id: uuid.UUID,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._pubsub = pubsub
        self._report_id = report_id

    async def events(
        self, user_id: uuid.UUID, after_id: int = 0, *, poll_interval_s: float = POLL_INTERVAL_S
    ) -> AsyncIterator[StoredEvent]:
        """Yield the user's events with id > `after_id`, then new ones as they are published,
        until the subscription fails (RedisError)."""
        last_id = after_id
        while True:
            async for event in self._read_after(user_id, last_id):
                yield event
                last_id = event.id
            message = await self._pubsub.get_message(
                ignore_subscribe_messages=True, timeout=poll_interval_s
            )
            while message is not None and _already_sent(message, last_id):
                # Already sent (it was in a batch we read). Skip the extra query.
                message = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=0)

    async def _read_after(self, user_id: uuid.UUID, after_id: int) -> AsyncIterator[StoredEvent]:
        while True:
            async with self._sessionmaker() as session:
                rows = await run_events.list_after(
                    session, user_id, self._report_id, after_id, REPLAY_BATCH
                )
            for row in rows:
                yield StoredEvent(id=row.id, type=row.type, payload=row.payload)
            if len(rows) < REPLAY_BATCH:
                return
            after_id = rows[-1].id


def _already_sent(message: dict[str, Any], last_id: int) -> bool:
    """True if the message announces an event we already sent. Anything unexpected is False,
    which just costs one extra read."""
    try:
        return int(message["data"]) <= last_id
    except (KeyError, TypeError, ValueError):
        return False
