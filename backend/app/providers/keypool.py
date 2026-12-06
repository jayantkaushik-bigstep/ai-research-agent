"""API key pooling: when one key runs out, the next one takes over at once.

A provider may have several keys (`GROQ_API_KEYS`, `GOOGLE_API_KEYS`, `TAVILY_API_KEYS` hold the
extra ones; see `Settings.api_keys`). A call that fails because its key is spent (rate limit,
quota, revoked) puts that key on a short cooldown, and the next call starts with a key that is
not cooling down. Only the failed call itself moves to the next key straight away; it doesn't
retry the dead one first.

The cooldown lives in this process. The API and the worker each learn separately that a key is
spent, which costs at most one failed call per process per cooldown. Keys are tracked by a short
hash, so a key never appears in a log line or a repr (Contract 6).
"""

import hashlib
import logging
import time
from typing import Any

from langchain_core.runnables import Runnable, RunnableConfig

logger = logging.getLogger(__name__)

COOLDOWN_S = 60.0  # per-minute limits clear within a minute; a spent daily quota is retried then

# HTTP statuses that mean "this key can't be used right now": rate limited, quota used up
# (some providers answer 402), bad or revoked key, key not allowed.
_EXHAUSTED_STATUS = {401, 402, 403, 429}
# Vendor error classes without a usable status (Gemini's, Tavily's), matched by name.
_EXHAUSTED_NAMES = ("RateLimit", "ResourceExhausted", "UsageLimit", "InvalidAPIKey", "Forbidden")

_cooldown_until: dict[str, float] = {}


def key_id(key: str) -> str:
    """A short stable fingerprint, safe to log."""
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def is_key_exhausted(exc: BaseException) -> bool:
    """The error says this key is out (not that the request or the service is at fault)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, "status_code", None) or getattr(current, "code", None)
        if isinstance(status, int) and status in _EXHAUSTED_STATUS:
            return True
        if any(name in type(current).__name__ for name in _EXHAUSTED_NAMES):
            return True
        current = current.__cause__
    return False


def mark_exhausted(provider: str, key: str, *, cooldown_s: float = COOLDOWN_S) -> None:
    _cooldown_until[key_id(key)] = time.monotonic() + cooldown_s
    logger.warning("%s API key %s is exhausted; switching to the next key", provider, key_id(key))


def is_cooling(key: str) -> bool:
    until = _cooldown_until.get(key_id(key))
    return until is not None and time.monotonic() < until


def order_keys(keys: list[str]) -> list[str]:
    """Keys that aren't cooling down first, in their configured order; cooling ones last, as a
    last resort (a cooldown is a guess, and every key may be spent)."""
    return [k for k in keys if not is_cooling(k)] + [k for k in keys if is_cooling(k)]


def reset() -> None:
    """Forget every cooldown (tests)."""
    _cooldown_until.clear()


class KeyTracked(Runnable[Any, Any]):
    """Runs `inner` (a model built on `key`); a key-exhausted error starts the key's cooldown
    and is re-raised, so the fallback chain moves on to the next key."""

    def __init__(self, inner: Runnable[Any, Any], provider: str, key: str) -> None:
        self._inner = inner
        self._provider = provider
        self._key = key

    def __repr__(self) -> str:  # never show the key
        return f"KeyTracked({self._provider}, {key_id(self._key)})"

    def invoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        try:
            return self._inner.invoke(input, config, **kwargs)
        except Exception as exc:
            if is_key_exhausted(exc):
                mark_exhausted(self._provider, self._key)
            raise

    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        try:
            return await self._inner.ainvoke(input, config, **kwargs)
        except Exception as exc:
            if is_key_exhausted(exc):
                mark_exhausted(self._provider, self._key)
            raise
