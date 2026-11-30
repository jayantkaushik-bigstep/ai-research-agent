"""Redis token-bucket limiter (RP-5), against a real Redis (`make test-deps`).

Every test uses its own random key prefix and never flushes the database.
"""

import asyncio
import logging
import time
import uuid

import pytest
import redis

from app.providers.ratelimit import RedisRateLimiter

UNREACHABLE = "redis://127.0.0.1:1/0"


@pytest.fixture
def prefix() -> str:
    return f"test:ratelimit:{uuid.uuid4().hex}"


def limiter(redis_url: str, prefix: str, provider: str = "groq", **limits: int) -> RedisRateLimiter:
    return RedisRateLimiter(redis_url, provider, key_prefix=prefix, max_poll_s=0.05, **limits)


def test_unlimited_limiter_never_touches_redis() -> None:
    unreachable = RedisRateLimiter(UNREACHABLE, "groq")
    assert unreachable.acquire(blocking=False) is True
    unreachable.settle_tokens(1_000)  # no-op, no connection attempt


async def test_redis_outage_fails_open_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    lim = RedisRateLimiter(UNREACHABLE, "groq", requests_per_minute=1, tokens_per_minute=100)
    with caplog.at_level(logging.WARNING):
        assert lim.acquire() is True
        assert await lim.aacquire() is True
        lim.settle_tokens(50)
    assert "Rate limiter for groq unavailable" in caplog.text
    assert "127.0.0.1:1" not in caplog.text  # the URL (which may hold a password) isn't logged


def test_request_budget_blocks_when_spent(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, requests_per_minute=2)
    assert lim.acquire(blocking=False) is True
    assert lim.acquire(blocking=False) is True
    assert lim.acquire(blocking=False) is False


def test_blocking_acquire_waits_for_refill(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, requests_per_minute=240)  # one request every 250 ms
    client = redis.Redis.from_url(redis_url)
    seconds, micros = client.time()
    client.hset(
        f"{prefix}:groq:requests", mapping={"level": 0, "ts": seconds * 1000 + micros // 1000}
    )
    started = time.monotonic()
    assert lim.acquire(blocking=True) is True
    assert 0.15 <= time.monotonic() - started < 2.0


def test_parallel_calls_reserve_tokens_up_front(redis_url: str, prefix: str) -> None:
    """Two calls can't both start on a budget that only covers one reservation."""
    lim = limiter(redis_url, prefix, tokens_per_minute=1000, token_reserve=600)
    assert lim.acquire(blocking=False) is True
    assert lim.acquire(blocking=False) is False


def test_settling_hands_back_unused_reservation(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, tokens_per_minute=1000, token_reserve=600)
    assert lim.acquire(blocking=False) is True
    lim.settle_tokens(100)  # used 100 of the 600 reserved
    assert lim.acquire(blocking=False) is True


def test_heavy_usage_blocks_until_refilled(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, tokens_per_minute=1000, token_reserve=100)
    assert lim.acquire(blocking=False) is True
    lim.settle_tokens(2_500)  # far beyond the reservation and the whole minute's budget
    assert lim.acquire(blocking=False) is False


def test_reservation_larger_than_budget_is_capped(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, tokens_per_minute=100, token_reserve=1_000)
    assert lim.acquire(blocking=False) is True  # would never succeed without the cap
    assert lim.acquire(blocking=False) is False


def test_deeply_negative_bucket_does_not_expire_early(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, tokens_per_minute=60)  # refills 1 token per second
    lim.settle_tokens(1_000)
    ttl_ms = redis.Redis.from_url(redis_url).pttl(f"{prefix}:groq:tokens")
    assert ttl_ms > 900_000  # ~1000 s to refill, far more than the 120 s minimum


def test_budget_is_shared_between_processes(redis_url: str, prefix: str) -> None:
    """Two limiter objects (as in the API and the worker) draw from the same Redis bucket."""
    api_side = limiter(redis_url, prefix, requests_per_minute=1)
    worker_side = limiter(redis_url, prefix, requests_per_minute=1)
    assert api_side.acquire(blocking=False) is True
    assert worker_side.acquire(blocking=False) is False


def test_providers_have_separate_budgets(redis_url: str, prefix: str) -> None:
    assert limiter(redis_url, prefix, "groq", requests_per_minute=1).acquire(blocking=False)
    assert limiter(redis_url, prefix, "gemini", requests_per_minute=1).acquire(blocking=False)


async def test_async_acquire(redis_url: str, prefix: str) -> None:
    lim = limiter(redis_url, prefix, requests_per_minute=1)
    assert await lim.aacquire(blocking=False) is True
    assert await lim.aacquire(blocking=False) is False


def test_async_acquire_works_across_event_loops(redis_url: str, prefix: str) -> None:
    """The limiter is cached per process and outlives event loops (e.g. one per job)."""
    lim = limiter(redis_url, prefix, requests_per_minute=100)
    results = [asyncio.run(lim.aacquire(blocking=False)) for _ in range(3)]
    assert results == [True, True, True]
