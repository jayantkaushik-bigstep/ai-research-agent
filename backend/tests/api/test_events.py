"""Run event bus and SSE (RP-19).

Runs against the throwaway test Postgres + Redis (`make test-deps`). The SSE tests start the real
app on a local uvicorn server (port chosen by the OS), because streamed responses need a real
connection: the test clients buffer the whole body. Redis channels are `run:{random report id}`.

Covered:
- publish stores the event and announces its id on `run:{report_id}`; invalid types are refused
- a Redis failure on publish still stores the event; a live listener gets it on its next poll
- an event published while the replay runs arrives through the subscription (no poll needed)
- reconnect (Last-Event-ID header, or ?last_event_id=, larger wins) gets exactly the missed
  events, in order, with no duplicates, in the wire format the web reads (event = type,
  data = payload)
- unknown report, another user's report → 404; bad last event id → 422; Redis down → 503;
  all before the stream starts, with the usual error body
- heartbeat comment while idle
- concurrent publishers: a live listener gets every event, in id order, even when an earlier
  id commits after a later one started
- a listener that stops reading doesn't hold up the publisher or other listeners
- replay is batched and only returns the user's own events
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager

import httpx
import pytest
import uvicorn
from redis.asyncio import Redis
from sqlalchemy import Engine, delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.db.models import User
from app.db.repositories import run_events
from app.deps import LOCAL_USER_ID
from app.events import bus as bus_module
from app.events.bus import EventBus, StoredEvent, channel
from app.main import create_app
from tests.db.factories import add_report, add_user

TIMEOUT_S = 5.0
CLOSED_PORT = 1  # nothing listens here: connections are refused at once


# ------------------------------------------------------------------------------------ fixtures


def _add_user_with_report(engine: Engine, user_id: uuid.UUID | None = None) -> Iterator[uuid.UUID]:
    with engine.begin() as conn:
        user_id = add_user(conn, user_id=user_id)
        report_id = add_report(conn, user_id)
    yield report_id
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == user_id))  # cascades to reports, run_events


@pytest.fixture
def report_id(engine: Engine) -> Iterator[uuid.UUID]:
    """A report of the built-in local user."""
    yield from _add_user_with_report(engine, LOCAL_USER_ID)


@pytest.fixture
def other_users_report_id(engine: Engine) -> Iterator[uuid.UUID]:
    yield from _add_user_with_report(engine)


@pytest.fixture
async def sessionmaker(
    engine: Engine, database_url: str
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client = Redis.from_url(redis_url)
    yield client
    await client.aclose()


@pytest.fixture
def bus(sessionmaker: async_sessionmaker[AsyncSession], redis: Redis) -> EventBus:
    return EventBus(sessionmaker, redis)


@asynccontextmanager
async def _serve(database_url: str, redis_url: str) -> AsyncIterator[str]:
    """The real app (lifespan included) on a local port; yields its base URL."""
    settings = Settings(_env_file=None, env="test", database_url=database_url, redis_url=redis_url)
    config = uvicorn.Config(
        create_app(settings), host="127.0.0.1", port=0, log_config=None, lifespan="on"
    )
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve())
    async with asyncio.timeout(TIMEOUT_S):
        while not srv.started:
            if task.done():
                task.result()  # startup failed: raise its error
            await asyncio.sleep(0.01)
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, TIMEOUT_S)


@pytest.fixture
async def server(engine: Engine, database_url: str, redis_url: str) -> AsyncIterator[str]:
    async with _serve(database_url, redis_url) as url:
        yield url


# ------------------------------------------------------------------------------------- helpers


@asynccontextmanager
async def _listen(
    bus: EventBus,
    report_id: uuid.UUID,
    user_id: uuid.UUID = LOCAL_USER_ID,
    after_id: int = 0,
    poll_interval_s: float = bus_module.POLL_INTERVAL_S,
) -> AsyncIterator[AsyncIterator[StoredEvent]]:
    async with AsyncExitStack() as stack:
        subscription = await stack.enter_async_context(bus.subscribe(report_id))
        events = subscription.events(user_id, after_id, poll_interval_s=poll_interval_s)
        yield await stack.enter_async_context(aclosing(events))


async def _take(listener: AsyncIterator[StoredEvent], n: int) -> list[int]:
    async with asyncio.timeout(TIMEOUT_S):
        return [(await anext(listener)).id for _ in range(n)]


async def _messages(response: httpx.Response) -> AsyncIterator[dict[str, str]]:
    """Parse an SSE body into messages: {"id", "event", "data"} for events, {"comment"} for
    comments."""
    fields: dict[str, str] = {}
    async for line in response.aiter_lines():
        if not line:
            if fields:
                yield fields
            fields = {}
        elif line.startswith(":"):
            fields["comment"] = line[1:].strip()
        else:
            key, _, value = line.partition(":")
            fields[key] = value.removeprefix(" ")


async def _take_events(messages: AsyncIterator[dict[str, str]], n: int) -> list[dict[str, str]]:
    """The next `n` events (comments skipped) from one stream's `_messages`."""
    events: list[dict[str, str]] = []
    async with asyncio.timeout(TIMEOUT_S):
        async for message in messages:
            if "id" in message:
                events.append(message)
                if len(events) == n:
                    return events
    raise AssertionError(f"stream ended after {len(events)} of {n} events")


def _ids(events: list[dict[str, str]]) -> list[int]:
    return [int(e["id"]) for e in events]


# -------------------------------------------------------------------------------------- bus


async def test_publish_stores_the_event_and_announces_its_id(
    bus: EventBus, redis: Redis, report_id: uuid.UUID
) -> None:
    async with redis.pubsub() as pubsub:
        await pubsub.subscribe(channel(report_id))
        await pubsub.get_message(timeout=TIMEOUT_S)  # subscribe confirmation
        event_id = await bus.publish(report_id, "progress", {"completed": 1, "total": 3})
        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=TIMEOUT_S)

    assert message is not None
    assert message["channel"] == f"run:{report_id}".encode()
    assert message["data"] == str(event_id).encode()

    async with _listen(bus, report_id) as listener, asyncio.timeout(TIMEOUT_S):
        event = await anext(listener)
    assert event == StoredEvent(event_id, "progress", {"completed": 1, "total": 3})


@pytest.mark.parametrize("bad_type", ["error", "Status", "two words", "line\nbreak", "", "x" * 65])
async def test_publish_refuses_types_that_are_not_safe_event_names(
    bus: EventBus, report_id: uuid.UUID, bad_type: str
) -> None:
    with pytest.raises(ValueError, match="Invalid run event type"):
        await bus.publish(report_id, bad_type)


async def test_redis_failure_on_publish_still_reaches_listeners_by_polling(
    bus: EventBus,
    sessionmaker: async_sessionmaker[AsyncSession],
    report_id: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis_down = Redis.from_url(f"redis://127.0.0.1:{CLOSED_PORT}/0")
    bus_without_redis = EventBus(sessionmaker, redis_down)

    async with _listen(bus, report_id, poll_interval_s=0.1) as listener:
        waiting = asyncio.create_task(anext(listener))
        await asyncio.sleep(0.3)  # the listener is now waiting for a Redis message
        event_id = await bus_without_redis.publish(report_id, "status", {"status": "planning"})
        async with asyncio.timeout(TIMEOUT_S):
            assert (await waiting).id == event_id
    await redis_down.aclose()

    assert "not announced on Redis" in caplog.text


async def test_an_event_published_during_the_replay_arrives_without_polling(
    bus: EventBus, report_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subscription is live before the replay reads, so the Redis message is not missed."""
    real_list_after = run_events.list_after
    published: list[int] = []

    async def list_after_then_publish(*args: object, **kwargs: object) -> list[object]:
        rows = await real_list_after(*args, **kwargs)  # type: ignore[arg-type]
        if not published:
            published.append(await bus.publish(report_id, "status", {"status": "researching"}))
        return rows

    monkeypatch.setattr(run_events, "list_after", list_after_then_publish)

    async with _listen(bus, report_id, poll_interval_s=60) as listener:
        assert await _take(listener, 1) == published


async def test_concurrent_publishers_reach_a_live_listener_in_id_order(
    bus: EventBus,
    sessionmaker: async_sessionmaker[AsyncSession],
    report_id: uuid.UUID,
) -> None:
    async with _listen(bus, report_id, poll_interval_s=0.1) as listener:
        first = await bus.publish(report_id, "status", {"status": "planning"})
        assert await _take(listener, 1) == [first]  # the listener is live from here

        # A publisher that got its id first but commits last must not be skipped: without the
        # per-report lock, the later event would become visible first and the listener would
        # move past the earlier id for good.
        async with sessionmaker() as slow_writer:
            earlier = await run_events.add(slow_writer, report_id, "progress", {})
            later_task = asyncio.create_task(bus.publish(report_id, "progress"))
            await asyncio.sleep(0.3)  # the later publisher is now waiting on the lock
            assert not later_task.done()
            await slow_writer.commit()
        later = await asyncio.wait_for(later_task, TIMEOUT_S)
        assert await _take(listener, 2) == [earlier, later]

        published = await asyncio.gather(
            *(bus.publish(report_id, "progress", {"n": n}) for n in range(30))
        )
        received = await _take(listener, 30)

    assert received == sorted(published)


async def test_a_listener_that_stops_reading_blocks_no_one(
    bus: EventBus, report_id: uuid.UUID
) -> None:
    first = await bus.publish(report_id, "status", {"status": "planning"})
    async with _listen(bus, report_id) as slow, _listen(bus, report_id) as fast:
        assert await _take(slow, 1) == [first]
        assert await _take(fast, 1) == [first]

        async with asyncio.timeout(TIMEOUT_S):  # publishing never waits for listeners
            published = [await bus.publish(report_id, "progress", {"n": n}) for n in range(50)]
        assert await _take(fast, 50) == published
        # The slow listener picks up where it stopped.
        assert await _take(slow, 50) == published


async def test_replay_is_batched_and_returns_only_the_users_events(
    bus: EventBus,
    report_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bus_module, "REPLAY_BATCH", 2)
    ids = [await bus.publish(report_id, "progress", {"n": n}) for n in range(5)]

    async with _listen(bus, report_id, after_id=ids[0]) as listener:
        assert await _take(listener, 4) == ids[1:]

    async with _listen(bus, report_id, user_id=uuid.uuid4(), poll_interval_s=0.05) as stranger:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(anext(stranger), 0.3)


# -------------------------------------------------------------------------------------- SSE


async def test_reconnect_gets_missed_events_in_order_without_duplicates(
    server: str, bus: EventBus, report_id: uuid.UUID
) -> None:
    url = f"{server}/api/reports/{report_id}/events"
    before = [await bus.publish(report_id, "progress", {"n": n}) for n in range(3)]

    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        async with client.stream("GET", url) as response:
            assert response.status_code == 200
            messages = _messages(response)
            replayed = await _take_events(messages, 3)
            live_id = await bus.publish(report_id, "status", {"status": "researching"})
            live = await _take_events(messages, 1)

        assert _ids(replayed) == before
        assert _ids(live) == [live_id]
        # The format web/src/hooks/useRunEvents.ts reads: event name = type, data = payload.
        assert live[0]["event"] == "status"
        assert json.loads(live[0]["data"]) == {"status": "researching"}

        # The browser reconnects by itself with the Last-Event-ID header.
        missed = [await bus.publish(report_id, "progress", {"n": n}) for n in (4, 5)]
        headers = {"Last-Event-ID": live[0]["id"]}
        async with client.stream("GET", url, headers=headers) as response:
            messages = _messages(response)
            resumed = await _take_events(messages, 2)
            # Nothing else was replayed: the next message is a new event.
            sentinel = await bus.publish(report_id, "status", {"status": "awaiting_feedback"})
            after = await _take_events(messages, 1)

        assert _ids(resumed) == missed
        assert _ids(after) == [sentinel]

        last = await bus.publish(report_id, "status", {"status": "done"})

        # The web app reopens the stream itself with ?last_event_id=.
        params = {"last_event_id": str(missed[1])}
        async with client.stream("GET", url, params=params) as response:
            assert _ids(await _take_events(_messages(response), 2)) == [sentinel, last]

        # When the browser retries that URL it adds a newer Last-Event-ID: the larger one wins.
        params = {"last_event_id": str(missed[0])}
        newer = {"Last-Event-ID": str(sentinel)}
        async with client.stream("GET", url, params=params, headers=newer) as response:
            assert _ids(await _take_events(_messages(response), 1)) == [last]


@pytest.mark.parametrize(
    ("target", "headers", "query", "status", "error"),
    [
        ("unknown", {}, "", 404, "Not found"),
        ("other_user", {}, "", 404, "Not found"),
        ("own", {"Last-Event-ID": "abc"}, "", 422, "Invalid request"),
        ("own", {"Last-Event-ID": "-1"}, "", 422, "Invalid request"),
        ("own", {"Last-Event-ID": str(2**63)}, "", 422, "Invalid request"),
        ("own", {}, "?last_event_id=abc", 422, "Invalid request"),
    ],
)
async def test_stream_is_refused_before_it_starts(
    server: str,
    report_id: uuid.UUID,
    other_users_report_id: uuid.UUID,
    target: str,
    headers: dict[str, str],
    query: str,
    status: int,
    error: str,
) -> None:
    rid = {"unknown": uuid.uuid4(), "other_user": other_users_report_id, "own": report_id}[target]
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        response = await client.get(f"{server}/api/reports/{rid}/events{query}", headers=headers)

    assert response.status_code == status
    body = response.json()
    assert body["error"] == error
    assert body["request_id"] == response.headers["X-Request-ID"]


async def test_redis_down_is_a_503_before_the_stream_starts(
    engine: Engine, database_url: str, report_id: uuid.UUID
) -> None:
    async with (
        _serve(database_url, f"redis://127.0.0.1:{CLOSED_PORT}/0") as url,
        httpx.AsyncClient(timeout=TIMEOUT_S) as client,
    ):
        response = await client.get(f"{url}/api/reports/{report_id}/events")

    assert response.status_code == 503
    assert response.json() == {
        "error": "Progress stream unavailable",
        "request_id": response.headers["X-Request-ID"],
    }


async def test_heartbeat_is_sent_while_idle(
    server: str, report_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FastAPI's SSE keep-alive interval (15 s in production), shortened for the test.
    monkeypatch.setattr("fastapi.routing._PING_INTERVAL", 0.1)

    url = f"{server}/api/reports/{report_id}/events"
    async with (
        httpx.AsyncClient(timeout=TIMEOUT_S) as client,
        client.stream("GET", url) as response,
    ):
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        async with asyncio.timeout(TIMEOUT_S):
            first = await anext(_messages(response))

    assert first == {"comment": "ping"}
