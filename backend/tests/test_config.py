"""Settings validation (RP-2). Hermetic: never reads a developer's .env or shell variables."""

import pytest
from pydantic import ValidationError

from app.config import REPO_ROOT, Settings, _event_loop_policy_class

PROD_SECRET = "test-jwt-secret-" + "x" * 40  # synthetic, long enough for prod
GROQ_KEY = "test-groq-key-xxxx"


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


def prod(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "env": "prod",
        "jwt_secret": PROD_SECRET,
        "llm_provider": "groq",
        "groq_api_key": GROQ_KEY,
        "model_fast": "fast-model",
        "model_strong": "strong-model",
        "search_provider": "ddgs",
    }
    return make(**{**base, **overrides})


def test_dev_defaults_load() -> None:
    s = make()
    assert s.env == "dev"
    assert (s.llm_provider, s.search_provider) == ("fake", "fake")
    assert (s.pipeline_version, s.verify_enabled) == ("v2", True)
    assert (s.reports_per_day, s.chat_msgs_per_day, s.feedback_per_report) == (3, 50, 10)
    assert s.analyses_per_day == 10
    assert s.chat_min_score is None
    # dev gets a random per-process JWT secret instead of a hardcoded one
    assert s.jwt_secret is not None
    assert len(s.jwt_secret.get_secret_value()) >= 32
    assert make().jwt_secret != s.jwt_secret


def test_env_example_template_loads() -> None:
    # The committed template must stay a working dev config (fake providers, no keys)
    s = Settings(_env_file=REPO_ROOT / ".env.example")
    assert (s.env, s.llm_provider, s.search_provider) == ("dev", "fake", "fake")
    # 127.0.0.1, not localhost: the slow IPv6-then-IPv4 fallback on native Windows can blow
    # the connection pool's timeout once the selector event loop policy is in effect (RP-55)
    assert "127.0.0.1" in s.database_url
    assert "127.0.0.1" in s.redis_url


def test_default_database_and_redis_urls_use_127_0_0_1() -> None:
    s = make()
    assert "127.0.0.1" in s.database_url
    assert "127.0.0.1" in s.redis_url


def test_reads_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPORTS_PER_DAY", "5")
    monkeypatch.setenv("PIPELINE_VERSION", "v1")
    monkeypatch.setenv("VERIFY_ENABLED", "false")
    s = make()
    assert (s.reports_per_day, s.pipeline_version, s.verify_enabled) == (5, "v1", False)


def test_empty_values_count_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # `.env.example` ships keys like `LLM_FALLBACK_PROVIDER=`; they must not fail validation
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "")
    monkeypatch.setenv("CHAT_MIN_SCORE", "")
    s = make()
    assert s.llm_fallback_provider is None
    assert s.chat_min_score is None


def test_fallback_to_fake_needs_no_model_names() -> None:
    assert prod(env="dev", llm_fallback_provider="fake").llm_fallback_provider == "fake"


def test_rate_limits_per_provider() -> None:
    s = make(groq_rpm=30, groq_tpm=6000, gemini_rpm=10)
    assert s.rate_limits("groq") == (30, 6000)
    assert s.rate_limits("gemini") == (10, None)
    assert s.rate_limits("ollama") == (None, None)
    assert s.rate_limits("fake") == (None, None)


def test_valid_prod_config_loads() -> None:
    s = prod()
    assert s.env == "prod"
    assert s.jwt_secret is not None
    assert s.jwt_secret.get_secret_value() == PROD_SECRET


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"jwt_secret": None}, "JWT_SECRET is required"),
        ({"jwt_secret": "change-me"}, "JWT_SECRET must be a random value"),
        ({"jwt_secret": "short-secret"}, "JWT_SECRET must be a random value"),
        ({"llm_provider": "fake"}, "fake LLM/search/embedding providers are not allowed"),
        ({"search_provider": "fake"}, "fake LLM/search/embedding providers are not allowed"),
        ({"llm_fallback_provider": "fake"}, "fake LLM/search/embedding providers are not allowed"),
        ({"embedding_provider": "fake"}, "fake LLM/search/embedding providers are not allowed"),
    ],
)
def test_prod_rejects_unsafe_config(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        prod(**overrides)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"groq_api_key": None}, "needs GROQ_API_KEY"),
        ({"llm_provider": "gemini"}, "needs GOOGLE_API_KEY"),
        ({"llm_fallback_provider": "gemini"}, "needs GOOGLE_API_KEY"),
        ({"model_strong": None}, "needs MODEL_FAST and MODEL_STRONG"),
        ({"search_provider": "tavily"}, "needs TAVILY_API_KEY"),
        ({"llm_fallback_provider": "groq"}, "must differ from LLM_PROVIDER"),
        (
            {"llm_fallback_provider": "gemini", "google_api_key": "test-google-key"},
            "needs FALLBACK_MODEL_FAST and FALLBACK_MODEL_STRONG",
        ),
    ],
)
def test_provider_requirements(overrides: dict[str, object], message: str) -> None:
    # Checked in every env, so a dev using a real provider also fails fast
    with pytest.raises(ValidationError, match=message):
        prod(env="dev", **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"llm_provider": "openai"},
        {"llm_fallback_provider": "claude"},
        {"search_provider": "bing"},
        {"pipeline_version": "v3"},
        {"env": "staging"},
    ],
)
def test_unknown_values_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make(**overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"reports_per_day": 0},
        {"chat_msgs_per_day": -1},
        {"analyses_per_day": 0},
        {"chat_min_score": 1.5},
        {"groq_rpm": 0},
        {"gemini_tpm": -5},
        {"llm_timeout_s": 0},
        {"search_timeout_s": 0},
        {"llm_calls_per_day": 0},
    ],
)
def test_out_of_range_numbers_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make(**overrides)


def test_errors_never_include_secret_values() -> None:
    leaked_secret = "short-but-secret-value"
    with pytest.raises(ValidationError) as exc:
        prod(jwt_secret=leaked_secret, search_provider="tavily")
    text = str(exc.value)
    assert leaked_secret not in text
    assert GROQ_KEY not in text
    assert PROD_SECRET not in text


def test_secrets_are_masked_in_repr() -> None:
    assert GROQ_KEY not in repr(prod())


def test_windows_gets_the_selector_event_loop_policy() -> None:
    # psycopg3's async mode rejects Windows's default ProactorEventLoop (RP-55); this is the
    # decision import time acts on, checked here without mutating the real global policy.
    assert _event_loop_policy_class("win32") == "WindowsSelectorEventLoopPolicy"


@pytest.mark.parametrize("platform", ["linux", "darwin", "cygwin"])
def test_other_platforms_keep_the_default_event_loop_policy(platform: str) -> None:
    assert _event_loop_policy_class(platform) is None
