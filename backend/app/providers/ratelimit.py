"""Redis token-bucket rate limiter shared by every process (RP-5).

Free-tier LLM providers limit both requests and tokens per minute. The API and the worker run
in separate processes, so the budget lives in Redis and is updated atomically by Lua scripts
using Redis's own clock.

- Requests: each call takes one token from the request bucket before it is sent.
- Tokens: each call reserves an estimated `token_reserve` tokens before it is sent, so parallel
  calls can't all start on the same budget. After the response, the difference between actual
  usage and the reservation is settled (the bucket may go negative, delaying later calls).

If Redis is unreachable the limiter **fails open**: it logs a warning and lets the call through,
so a Redis problem never blocks every LLM call. The provider's own 429s are still handled by
retry and fallback in `llm.py`.

Plugs into LangChain through `BaseRateLimiter`, so chat models accept it as `rate_limiter=`.
"""

import asyncio
import logging
import time
import weakref
from typing import Any

import redis
import redis.asyncio as aioredis
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.rate_limiters import BaseRateLimiter

logger = logging.getLogger(__name__)

KEY_PREFIX = "ratelimit:llm"
_MIN_EXPIRY_MS = 120_000
_REDIS_TIMEOUT_S = 1.0

# Shared Lua. A bucket is a hash {level, ts(ms)}. Its expiry covers the time to refill to full,
# so a deeply negative bucket can't expire early and come back full.
_REFILL = f"""
local function now_ms()
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local function refill(key, cap, rate, now)
  local v = redis.call('HMGET', key, 'level', 'ts')
  local level, ts = tonumber(v[1]), tonumber(v[2])
  if level == nil then return cap end
  return math.min(cap, level + (now - ts) * rate)
end
local function store(key, level, now, cap, rate)
  redis.call('HSET', key, 'level', level, 'ts', now)
  redis.call('PEXPIRE', key, math.max({_MIN_EXPIRY_MS}, math.ceil((cap - level) / rate)))
end
"""

# KEYS: request bucket, token bucket.
# ARGV: req_cap, req_rate/ms, tok_cap, tok_rate/ms, token_reserve (cap 0 = unlimited).
# Returns 0 when the call may start (taking 1 request and `reserve` tokens), else ms to wait.
_ACQUIRE = (
    _REFILL
    + """
local now = now_ms()
local rcap, rrate = tonumber(ARGV[1]), tonumber(ARGV[2])
local tcap, trate = tonumber(ARGV[3]), tonumber(ARGV[4])
local reserve = math.min(tonumber(ARGV[5]), tcap)
local wait = 0
local rlevel, tlevel
if rcap > 0 then
  rlevel = refill(KEYS[1], rcap, rrate, now)
  if rlevel < 1 then wait = math.max(wait, math.ceil((1 - rlevel) / rrate)) end
end
if tcap > 0 then
  tlevel = refill(KEYS[2], tcap, trate, now)
  if tlevel < reserve then wait = math.max(wait, math.ceil((reserve - tlevel) / trate)) end
end
if wait == 0 then
  if rcap > 0 then rlevel = rlevel - 1 end
  if tcap > 0 then tlevel = tlevel - reserve end
end
if rcap > 0 then store(KEYS[1], rlevel, now, rcap, rrate) end
if tcap > 0 then store(KEYS[2], tlevel, now, tcap, trate) end
return wait
"""
)

# KEYS: token bucket. ARGV: tok_cap, tok_rate/ms, delta. Positive delta = extra tokens used
# beyond the reservation; negative = unused reservation handed back.
_SETTLE = (
    _REFILL
    + """
local now = now_ms()
local cap, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local level = math.min(cap, refill(KEYS[1], cap, rate, now) - tonumber(ARGV[3]))
store(KEYS[1], level, now, cap, rate)
return 0
"""
)


class RedisRateLimiter(BaseRateLimiter):
    """Requests-per-minute and tokens-per-minute budget for one provider, shared via Redis."""

    def __init__(
        self,
        redis_url: str,
        provider: str,
        *,
        requests_per_minute: int | None = None,
        tokens_per_minute: int | None = None,
        token_reserve: int = 0,
        key_prefix: str = KEY_PREFIX,
        max_poll_s: float = 1.0,
    ) -> None:
        self.redis_url = redis_url
        self.provider = provider
        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self.token_reserve = token_reserve if tokens_per_minute else 0
        self._keys = [f"{key_prefix}:{provider}:requests", f"{key_prefix}:{provider}:tokens"]
        self._max_poll_s = max_poll_s
        self._sync: redis.Redis | None = None
        # One async client per event loop: a client's connections belong to the loop that
        # created them, and the limiter outlives loops (it is cached per process).
        self._async: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aioredis.Redis] = (
            weakref.WeakKeyDictionary()
        )

    @property
    def enabled(self) -> bool:
        return bool(self.requests_per_minute or self.tokens_per_minute)

    def _args(self) -> list[float]:
        rpm, tpm = self.requests_per_minute or 0, self.tokens_per_minute or 0
        return [rpm, rpm / 60_000, tpm, tpm / 60_000, self.token_reserve]

    def _client(self) -> redis.Redis:
        if self._sync is None:
            self._sync = redis.Redis.from_url(
                self.redis_url,
                socket_timeout=_REDIS_TIMEOUT_S,
                socket_connect_timeout=_REDIS_TIMEOUT_S,
            )
        return self._sync

    def _aclient(self) -> aioredis.Redis:
        loop = asyncio.get_running_loop()
        client = self._async.get(loop)
        if client is None:
            client = aioredis.Redis.from_url(
                self.redis_url,
                socket_timeout=_REDIS_TIMEOUT_S,
                socket_connect_timeout=_REDIS_TIMEOUT_S,
            )
            self._async[loop] = client
        return client

    def _fail_open(self, exc: Exception) -> bool:
        # The URL is not logged: it may contain a password.
        logger.warning(
            "Rate limiter for %s unavailable (%s); letting the call through",
            self.provider,
            type(exc).__name__,
        )
        return True

    def acquire(self, *, blocking: bool = True) -> bool:
        if not self.enabled:
            return True
        while True:
            try:
                wait_ms = int(self._client().eval(_ACQUIRE, 2, *self._keys, *self._args()))
            except redis.RedisError as exc:
                return self._fail_open(exc)
            if wait_ms == 0:
                return True
            if not blocking:
                return False
            time.sleep(min(wait_ms / 1000, self._max_poll_s))

    async def aacquire(self, *, blocking: bool = True) -> bool:
        if not self.enabled:
            return True
        while True:
            try:
                wait_ms = int(await self._aclient().eval(_ACQUIRE, 2, *self._keys, *self._args()))
            except redis.RedisError as exc:
                return self._fail_open(exc)
            if wait_ms == 0:
                return True
            if not blocking:
                return False
            await asyncio.sleep(min(wait_ms / 1000, self._max_poll_s))

    def settle_tokens(self, actual_tokens: int) -> None:
        """Record a finished call's real usage against its reservation."""
        if not self.tokens_per_minute:
            return
        tpm = self.tokens_per_minute
        delta = actual_tokens - self.token_reserve
        try:
            self._client().eval(_SETTLE, 1, self._keys[1], tpm, tpm / 60_000, delta)
        except redis.RedisError as exc:
            self._fail_open(exc)


class TokenUsageRecorder(BaseCallbackHandler):
    """Callback that settles each response's token usage with a `RedisRateLimiter`."""

    def __init__(self, limiter: RedisRateLimiter) -> None:
        self.limiter = limiter

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        self.limiter.settle_tokens(total_tokens(response))


def total_tokens(response: LLMResult) -> int:
    """Total tokens in a chat response, from the standard `usage_metadata` on each message."""
    total = 0
    for generations in response.generations:
        for generation in generations:
            usage = getattr(getattr(generation, "message", None), "usage_metadata", None)
            if usage:
                total += int(usage.get("total_tokens", 0))
    return total
