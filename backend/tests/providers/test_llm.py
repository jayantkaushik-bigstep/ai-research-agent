"""LLM provider factory (RP-5). No live providers: Groq HTTP is mocked with respx.

Gemini's SDK doesn't go through respx, so Gemini is only ever constructed here, never invoked;
its error handling is tested with the real exception classes, built offline.
"""

import groq
import httpx
import pytest
import redis
import respx
from google.genai import errors as genai_errors
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.runnables import RunnableWithFallbacks
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import (
    ChatGoogleGenerativeAIError,
    GoogleAPIError,
    GoogleRateLimitError,
)
from langchain_groq import ChatGroq
from langchain_ollama import ChatOllama
from pydantic import BaseModel

from app.config import Settings
from app.providers import keypool, llm
from app.providers.llm import RETRY_ATTEMPTS, build_chat_model, get_llm, is_transient
from app.providers.ratelimit import KEY_PREFIX, RedisRateLimiter, TokenUsageRecorder, total_tokens

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ = {
    "llm_provider": "groq",
    "groq_api_key": "test-groq-key-xxxx",
    "model_fast": "groq-fast",
    "model_strong": "groq-strong",
}
GEMINI_FALLBACK = {
    "llm_fallback_provider": "gemini",
    "google_api_key": "test-google-key-xxxx",
    "fallback_model_fast": "gemini-fast",
    "fallback_model_strong": "gemini-strong",
}


class Answer(BaseModel):
    text: str


@pytest.fixture(autouse=True)
def _fresh_limiters() -> None:
    llm._limiter.cache_clear()


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep retry backoff from slowing the suite down."""
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _s: None)


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def groq_error(status: int) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": "test error", "type": "test"}})


def groq_ok(content: str = "hello", total_tokens: int = 4) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "test",
            "object": "chat.completion",
            "created": 0,
            "model": "groq-strong",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": total_tokens},
        },
    )


def _model_name(model: object) -> str:
    return getattr(model, "model_name", None) or model.model  # type: ignore[attr-defined]


# ---------------------------------------------------------------- provider selection


@pytest.mark.parametrize(
    ("overrides", "tier", "cls", "model_name"),
    [
        (GROQ, "fast", ChatGroq, "groq-fast"),
        (GROQ, "strong", ChatGroq, "groq-strong"),
        (
            {
                "llm_provider": "gemini",
                "google_api_key": "test-google-key-xxxx",
                "model_fast": "g-f",
                "model_strong": "g-s",
            },
            "strong",
            ChatGoogleGenerativeAI,
            "g-s",
        ),
        (
            {"llm_provider": "ollama", "model_fast": "o-f", "model_strong": "o-s"},
            "fast",
            ChatOllama,
            "o-f",
        ),
    ],
)
def test_provider_and_model_selection(
    overrides: dict[str, object], tier: str, cls: type, model_name: str
) -> None:
    model = get_llm(tier, settings=make(**overrides)).bound  # type: ignore[arg-type]
    assert isinstance(model, cls)
    assert _model_name(model) == model_name


def test_fallback_uses_its_own_model_names() -> None:
    runnable = get_llm("strong", settings=make(**GROQ, **GEMINI_FALLBACK))
    assert isinstance(runnable, RunnableWithFallbacks)
    assert runnable.runnable.bound.model_name == "groq-strong"
    assert runnable.fallbacks[0].bound.model == "gemini-strong"


def test_provider_settings_applied() -> None:
    s = make(**GROQ, **GEMINI_FALLBACK, llm_timeout_s=12.5, ollama_base_url="http://ollama.test:1")
    groq_model = build_chat_model("groq", "m", s)
    gemini_model = build_chat_model("gemini", "m", s)
    ollama_model = build_chat_model("ollama", "m", s)
    # SDK retries off (our with_retry does the retrying), timeout and URL from settings
    assert (groq_model.max_retries, groq_model.request_timeout) == (0, 12.5)
    assert (gemini_model.max_retries, gemini_model.timeout) == (0, 12.5)
    assert ollama_model.base_url == "http://ollama.test:1"
    assert "test-groq-key-xxxx" not in repr(groq_model)


def test_unknown_provider_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        build_chat_model("openai", "m", make())


def test_structured_output_wraps_real_providers() -> None:
    runnable = get_llm("fast", schema=Answer, settings=make(**GROQ))
    assert not isinstance(runnable.bound, ChatGroq)  # structured-output chain inside the retry


# ---------------------------------------------------------------- fake provider


def test_fake_provider_is_deterministic_and_offline() -> None:
    with respx.mock(assert_all_called=False) as router:
        first = get_llm("fast", settings=make()).invoke("anything").content
        second = get_llm("fast", settings=make()).invoke("something else").content
        assert router.calls.call_count == 0
    assert first == second == "[fake fast response]"
    assert get_llm("strong", settings=make()).invoke("x").content == "[fake strong response]"


def test_fake_provider_rejects_structured_output() -> None:
    with pytest.raises(ValueError, match="can't produce structured output"):
        get_llm("fast", schema=Answer, settings=make())


def test_fake_fallback_is_skipped_for_structured_output() -> None:
    s = make(**GROQ, llm_fallback_provider="fake")
    assert isinstance(get_llm("fast", settings=s), RunnableWithFallbacks)
    assert not isinstance(get_llm("fast", schema=Answer, settings=s), RunnableWithFallbacks)


# ---------------------------------------------------------------- retry and fallback


@respx.mock
def test_rate_limited_primary_is_retried_then_falls_back() -> None:
    route = respx.post(GROQ_URL).mock(return_value=groq_error(429))
    result = get_llm("fast", settings=make(**GROQ, llm_fallback_provider="fake")).invoke("hi")
    assert result.content == "[fake fast response]"
    assert route.call_count == RETRY_ATTEMPTS


@respx.mock
def test_non_transient_error_skips_retry_but_still_falls_back() -> None:
    route = respx.post(GROQ_URL).mock(return_value=groq_error(401))
    result = get_llm("fast", settings=make(**GROQ, llm_fallback_provider="fake")).invoke("hi")
    assert result.content == "[fake fast response]"
    assert route.call_count == 1


@respx.mock
def test_without_fallback_the_error_surfaces_after_retries() -> None:
    route = respx.post(GROQ_URL).mock(return_value=groq_error(503))
    with pytest.raises(groq.InternalServerError):
        get_llm("fast", settings=make(**GROQ)).invoke("hi")
    assert route.call_count == RETRY_ATTEMPTS


@respx.mock
def test_successful_call_uses_configured_model_and_key() -> None:
    route = respx.post(GROQ_URL).mock(return_value=groq_ok())
    assert get_llm("strong", settings=make(**GROQ)).invoke("hi").content == "hello"
    request = route.calls.last.request
    assert request.headers["authorization"] == "Bearer test-groq-key-xxxx"
    assert b'"model":"groq-strong"' in request.content.replace(b" ", b"")


class _StatusError(Exception):
    def __init__(self, status: int) -> None:
        self.status_code = status


def _wrapped(cause: BaseException) -> ChatGoogleGenerativeAIError:
    err = ChatGoogleGenerativeAIError("wrapped")
    err.__cause__ = cause
    return err


def _genai_client_error(code: int) -> genai_errors.ClientError:
    return genai_errors.ClientError(code, {"error": {"code": code, "message": "test"}})


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        # Groq SDK errors carry status_code
        (_StatusError(429), True),
        (_StatusError(408), True),
        (_StatusError(500), True),
        (_StatusError(503), True),
        (_StatusError(400), False),
        (_StatusError(401), False),
        (_StatusError(404), False),
        # Gemini: LangChain's ModelError subclasses, and SDK errors wrapped as the cause
        (GoogleRateLimitError("rate limited"), True),
        (GoogleAPIError(503, {"error": {"code": 503}}), True),
        (_wrapped(_genai_client_error(408)), True),
        (_wrapped(_genai_client_error(400)), False),
        # Network
        (TimeoutError(), True),
        (ConnectionError(), True),
        (httpx.ConnectError("down"), True),
        # Not worth retrying
        (ValueError("bad output"), False),
        (redis.ConnectionError("limiter down"), False),  # the limiter fails open instead
    ],
)
def test_is_transient(exc: BaseException, transient: bool) -> None:
    assert is_transient(exc) is transient


# ---------------------------------------------------------------- key pool

KEYS = {**GROQ, "groq_api_keys": "test-groq-key-b, test-groq-key-c ,, test-groq-key-xxxx"}


def _auth(call: object) -> str:
    return call.request.headers["authorization"]  # type: ignore[attr-defined]


@pytest.fixture(autouse=True)
def _fresh_key_cooldowns() -> None:
    keypool.reset()


def test_api_keys_are_the_single_key_then_the_extras_without_blanks_or_duplicates() -> None:
    assert make(**KEYS).api_keys("groq") == [
        "test-groq-key-xxxx",
        "test-groq-key-b",
        "test-groq-key-c",
    ]
    assert make(**GROQ).api_keys("groq") == ["test-groq-key-xxxx"]
    assert make(**GROQ).api_keys("tavily") == []


@respx.mock
def test_spent_key_hands_the_call_to_the_next_key_at_once() -> None:
    route = respx.post(GROQ_URL).mock(side_effect=[groq_error(429), groq_ok("from b")])
    result = get_llm("strong", settings=make(**KEYS)).invoke("hi")
    assert result.content == "from b"
    # One call per key: the spent key is not retried before moving on.
    assert [_auth(c) for c in route.calls] == [
        "Bearer test-groq-key-xxxx",
        "Bearer test-groq-key-b",
    ]


@respx.mock
def test_spent_key_is_skipped_by_the_next_calls_until_its_cooldown_ends() -> None:
    route = respx.post(GROQ_URL).mock(side_effect=[groq_error(429), groq_ok(), groq_ok()])
    settings = make(**KEYS)
    get_llm("strong", settings=settings).invoke("one")
    get_llm("strong", settings=settings).invoke("two")
    assert [_auth(c) for c in route.calls][1:] == ["Bearer test-groq-key-b"] * 2

    keypool.reset()  # cooldown over: the first key is tried first again
    respx.post(GROQ_URL).mock(return_value=groq_ok())
    get_llm("strong", settings=settings).invoke("three")
    assert _auth(respx.calls.last) == "Bearer test-groq-key-xxxx"


@respx.mock
def test_every_key_spent_then_the_other_provider_answers() -> None:
    route = respx.post(GROQ_URL).mock(return_value=groq_error(429))
    settings = make(**KEYS, llm_fallback_provider="fake")
    assert get_llm("fast", settings=settings).invoke("hi").content == "[fake fast response]"
    # Keys a and b fail fast (1 call each); the last key keeps the normal retry (2 calls).
    assert route.call_count == 2 + RETRY_ATTEMPTS


@respx.mock
def test_a_bad_request_still_reaches_the_next_key_but_marks_no_cooldown() -> None:
    respx.post(GROQ_URL).mock(side_effect=[groq_error(400), groq_ok("from b")])
    assert get_llm("strong", settings=make(**KEYS)).invoke("hi").content == "from b"
    assert not keypool.is_cooling("test-groq-key-xxxx")


def test_key_pool_never_shows_a_key() -> None:
    chain = get_llm("strong", settings=make(**KEYS))
    assert "test-groq-key" not in repr(chain)


@pytest.mark.parametrize(
    ("exc", "exhausted"),
    [
        (_StatusError(429), True),
        (_StatusError(401), True),
        (_StatusError(403), True),
        (_StatusError(402), True),
        (_StatusError(400), False),
        (_StatusError(500), False),
        (GoogleRateLimitError("rate limited"), True),
        (_wrapped(_genai_client_error(429)), True),
        (_wrapped(_genai_client_error(400)), False),
        (ValueError("bad output"), False),
        (TimeoutError(), False),
    ],
)
def test_is_key_exhausted(exc: BaseException, exhausted: bool) -> None:
    assert keypool.is_key_exhausted(exc) is exhausted


# ---------------------------------------------------------------- rate limiter wiring


@pytest.mark.parametrize(
    ("limits", "has_limiter", "has_recorder"),
    [
        ({}, False, False),
        ({"groq_rpm": 30}, True, False),
        ({"groq_tpm": 6000}, True, True),
        ({"groq_rpm": 30, "groq_tpm": 6000}, True, True),
    ],
)
def test_rate_limiter_attached_only_when_limits_configured(
    limits: dict[str, int], has_limiter: bool, has_recorder: bool
) -> None:
    s = make(**GROQ, **limits, llm_token_reserve=500)
    model = build_chat_model("groq", "m", s)
    assert isinstance(model.rate_limiter, RedisRateLimiter) is has_limiter
    assert any(isinstance(cb, TokenUsageRecorder) for cb in model.callbacks or []) is has_recorder
    if has_limiter:
        lim = model.rate_limiter
        assert (lim.requests_per_minute, lim.tokens_per_minute) == (
            limits.get("groq_rpm"),
            limits.get("groq_tpm"),
        )
        assert lim.token_reserve == (500 if "groq_tpm" in limits else 0)
        # one shared limiter per provider in a process
        assert build_chat_model("groq", "other", s).rate_limiter is lim


def test_token_usage_is_settled_through_the_callback() -> None:
    class Spy(RedisRateLimiter):
        def __init__(self) -> None:
            super().__init__("redis://unused", "groq", tokens_per_minute=100)
            self.settled: list[int] = []

        def settle_tokens(self, actual_tokens: int) -> None:
            self.settled.append(actual_tokens)

    message = AIMessage(
        content="hi", usage_metadata={"input_tokens": 7, "output_tokens": 5, "total_tokens": 12}
    )
    spy = Spy()
    TokenUsageRecorder(spy).on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]))
    assert spy.settled == [12]
    assert total_tokens(LLMResult(generations=[[ChatGeneration(message=AIMessage("x"))]])) == 0


@pytest.mark.parametrize("use_async", [False, True])
@respx.mock
async def test_real_call_reserves_and_settles_tokens_in_redis(
    redis_url: str, use_async: bool
) -> None:
    """End to end: a rate-limited ChatGroq call reserves tokens, then settles real usage."""
    client = redis.Redis.from_url(redis_url)
    key = f"{KEY_PREFIX}:groq:tokens"
    client.delete(key)
    try:
        respx.post(GROQ_URL).mock(return_value=groq_ok(total_tokens=40))
        s = make(**GROQ, redis_url=redis_url, groq_tpm=6000, llm_token_reserve=1000)
        runnable = get_llm("fast", settings=s)
        if use_async:
            await runnable.ainvoke("hi")
        else:
            runnable.invoke("hi")
        level = float(client.hget(key, "level"))
        # 6000 - 1000 reserved + 960 handed back = 5960, plus a little refill
        assert 5960 <= level < 5970
    finally:
        client.delete(key)
