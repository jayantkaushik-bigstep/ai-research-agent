"""LLM provider factory (RP-5).

`get_llm(tier)` returns a ready-to-use runnable for the configured provider:

    primary model (+ structured output) .with_retry(transient errors, 2 attempts)
        .with_fallbacks([fallback model built the same way])   # if LLM_FALLBACK_PROVIDER is set

Retries and fallbacks are LangChain's own (`with_retry`, `with_fallbacks`); the provider SDKs'
built-in retries are turned off so attempts don't multiply. Model names come only from
settings (`.env`). Rate limits are shared Redis token buckets (`ratelimit.py`).

The return type is a `Runnable`, not a `BaseChatModel`: retry and fallback wrappers are
runnables, and structured output must be applied to each model before the fallback wrapper.
"""

from functools import lru_cache
from typing import Any, Literal

import groq
import httpx
from langchain_core.exceptions import ModelError
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import Runnable
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.providers.ratelimit import RedisRateLimiter, TokenUsageRecorder

Tier = Literal["fast", "strong"]

RETRY_ATTEMPTS = 2
_TRANSIENT_STATUS = {408, 429}


def get_llm(
    tier: Tier,
    *,
    schema: type[BaseModel] | None = None,
    settings: Settings | None = None,
) -> Runnable[Any, Any]:
    """The configured model for `tier`, with retry, fallback and rate limiting applied.

    With `schema`, the runnable returns an instance of that pydantic model.
    """
    s = settings or get_settings()
    primary = _with_retry(_model(s.llm_provider, tier, fallback=False, s=s), schema)
    if s.llm_fallback_provider is None:
        return primary
    if schema is not None and s.llm_fallback_provider == "fake":
        # Dev only (prod rejects a fake fallback): it can't produce structured output.
        return primary
    fallback = _with_retry(_model(s.llm_fallback_provider, tier, fallback=True, s=s), schema)
    return primary.with_fallbacks([fallback])


def is_transient(exc: BaseException) -> bool:
    """Worth retrying: rate limits, timeouts, connection drops and 5xx responses.

    Order: LangChain's provider-neutral `ModelError.is_retryable` (Gemini raises these), then an
    HTTP status on the error (Groq's SDK errors), then known network errors, then the cause
    (integrations sometimes wrap the SDK error, e.g. Gemini's 408).
    """
    if isinstance(exc, ModelError):
        return exc.is_retryable
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS or 500 <= status < 600
    if isinstance(
        exc, (TimeoutError, ConnectionError, httpx.TransportError, groq.APIConnectionError)
    ):
        return True
    cause = exc.__cause__
    return cause is not None and cause is not exc and is_transient(cause)


def _with_retry(model: BaseChatModel, schema: type[BaseModel] | None) -> Runnable[Any, Any]:
    if schema is not None:
        if isinstance(model, FakeListChatModel):
            raise ValueError(
                "The fake LLM provider can't produce structured output; tests should pass "
                "their own fake model for schema-based calls."
            )
        runnable: Runnable[Any, Any] = model.with_structured_output(schema)
    else:
        runnable = model
    return runnable.with_retry(
        retry_if_exception_type=is_transient, stop_after_attempt=RETRY_ATTEMPTS
    )


def _model(provider: str, tier: Tier, *, fallback: bool, s: Settings) -> BaseChatModel:
    if provider == "fake":
        return FakeListChatModel(responses=[f"[fake {tier} response]"])
    if fallback:
        name = s.fallback_model_fast if tier == "fast" else s.fallback_model_strong
    else:
        name = s.model_fast if tier == "fast" else s.model_strong
    if not name:  # Settings validation normally prevents this
        raise ValueError(f"No model name configured for provider {provider!r}, tier {tier!r}")
    return build_chat_model(provider, name, s)


def build_chat_model(provider: str, model_name: str, s: Settings) -> BaseChatModel:
    """One provider's chat model, with SDK retries off and the shared rate limiter attached."""
    limiter = _limiter(provider, s.redis_url, *s.rate_limits(provider), s.llm_token_reserve)
    extra: dict[str, Any] = {}
    if limiter is not None:
        extra["rate_limiter"] = limiter
        if limiter.tokens_per_minute:
            extra["callbacks"] = [TokenUsageRecorder(limiter)]

    if provider == "groq":
        return ChatGroq(
            model=model_name,
            api_key=s.groq_api_key,
            max_retries=0,
            timeout=s.llm_timeout_s,
            **extra,
        )
    if provider == "gemini":
        return ChatGoogleGenerativeAI(
            model=model_name,
            api_key=s.google_api_key,
            max_retries=0,
            timeout=s.llm_timeout_s,
            **extra,
        )
    if provider == "ollama":
        if s.ollama_base_url:
            extra["base_url"] = s.ollama_base_url
        return ChatOllama(model=model_name, client_kwargs={"timeout": s.llm_timeout_s}, **extra)
    raise ValueError(f"Unknown LLM provider {provider!r}")


@lru_cache
def _limiter(
    provider: str, redis_url: str, rpm: int | None, tpm: int | None, token_reserve: int
) -> RedisRateLimiter | None:
    """One limiter per provider and config, reused across calls (it holds Redis clients)."""
    if not (rpm or tpm):
        return None
    return RedisRateLimiter(
        redis_url,
        provider,
        requests_per_minute=rpm,
        tokens_per_minute=tpm,
        token_reserve=token_reserve,
    )
