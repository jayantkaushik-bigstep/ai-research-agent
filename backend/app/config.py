"""Application settings, loaded from environment variables and the repo-root `.env` (RP-2).

Model names, provider choices, quotas and pipeline switches live in `.env`, never in code.
Startup fails fast with a clear message when the configuration can't work, and error
messages never include the submitted values, so secrets don't leak into logs.
"""

import secrets
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _event_loop_policy_class(platform: str) -> str | None:
    """Name of the asyncio event loop policy class psycopg3's async mode needs on native
    Windows (RP-55), or None elsewhere. A name, not the class itself, so this stays callable
    (and testable) on every platform — `WindowsSelectorEventLoopPolicy` doesn't exist off
    Windows."""
    return "WindowsSelectorEventLoopPolicy" if platform == "win32" else None


if (_policy_name := _event_loop_policy_class(sys.platform)) is not None:
    # psycopg 3's async mode refuses Windows's default ProactorEventLoop outright
    # (psycopg.InterfaceError). This module is one of the first `app.*` imports in arq
    # (app.worker.main), alembic (migrations/env.py) and the test suite (tests/conftest.py),
    # so setting the policy here, before any of them creates their event loop, fixes all
    # three. It does NOT fix uvicorn (app.main): uvicorn 0.36+ passes its own explicit
    # `loop_factory` to `asyncio.run`, which ignores the global policy entirely — that path
    # is fixed separately in `app/winloop.py` (RP-55).
    import asyncio

    asyncio.set_event_loop_policy(getattr(asyncio, _policy_name)())

REPO_ROOT = Path(__file__).resolve().parents[2]

LLMProvider = Literal["groq", "gemini", "ollama", "fake"]
SearchProvider = Literal["ddgs", "tavily", "wikipedia", "fake"]

# Which API key each provider needs. Providers missing here need no key.
_LLM_KEY_FIELD: dict[str, str] = {"groq": "groq_api_key", "gemini": "google_api_key"}
_SEARCH_KEY_FIELD: dict[str, str] = {"tavily": "tavily_api_key"}

# Values copied from .env.example that must never reach production.
_PLACEHOLDER_SECRETS = {"change-me", "changeme", "secret"}
_MIN_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # `KEY=` in .env means "not set", not an empty string
        extra="ignore",
        hide_input_in_errors=True,  # never echo submitted values (secrets) in errors
    )

    # Core
    env: Literal["dev", "test", "prod"] = "dev"
    # `127.0.0.1`, not `localhost`: on native Windows, asyncio's selector event loop (needed
    # above) resolves `localhost` via a slow IPv6-then-IPv4 fallback against Docker Desktop's
    # port proxy, which only binds IPv4 — turning a near-instant connection into one that can
    # exceed the connection pool's timeout (RP-55).
    database_url: str = (
        "postgresql+psycopg://researchpilot:researchpilot@127.0.0.1:5432/researchpilot"
    )
    redis_url: str = "redis://127.0.0.1:6379/0"
    jwt_secret: SecretStr | None = None

    # LLM
    llm_provider: LLMProvider = "fake"
    llm_fallback_provider: LLMProvider | None = None
    model_fast: str | None = None
    model_strong: str | None = None
    # Model names differ per provider, so the fallback provider has its own pair.
    fallback_model_fast: str | None = None
    fallback_model_strong: str | None = None
    groq_api_key: SecretStr | None = None
    google_api_key: SecretStr | None = None
    # Extra keys for the same provider, comma-separated. A call whose key runs out moves to the
    # next one at once (app/providers/keypool.py). The single *_API_KEY above stays the first.
    groq_api_keys: SecretStr | None = None
    google_api_keys: SecretStr | None = None
    ollama_base_url: str | None = None
    llm_timeout_s: float = Field(default=60.0, gt=0)
    # Shared rate limits per provider (Redis token buckets). Unset = no limit. Set these from
    # the provider's current published limits; they change often.
    groq_rpm: int | None = Field(default=None, gt=0)
    groq_tpm: int | None = Field(default=None, gt=0)
    gemini_rpm: int | None = Field(default=None, gt=0)
    gemini_tpm: int | None = Field(default=None, gt=0)
    # Tokens each call reserves up front when a TPM limit is set; settled against real usage
    # after the call, so parallel calls can't all start on the same budget.
    llm_token_reserve: int = Field(default=1000, ge=0)

    # Search
    search_provider: SearchProvider = "fake"
    tavily_api_key: SecretStr | None = None
    tavily_api_keys: SecretStr | None = None  # extra keys, comma-separated
    search_timeout_s: float = Field(default=15.0, gt=0)
    # Wikipedia asks API clients to send a descriptive User-Agent. The default is generic on
    # purpose. If you add contact details, use a team address or project URL, never a personal
    # email (Contract 6: no personal data to outside services).
    wikipedia_user_agent: str = "research-agent/0.1 (python-httpx)"

    # Embeddings: bge-small via fastembed, or deterministic fakes. The model itself is fixed in
    # code (it sets the vector(384) column); only where it is cached is configurable.
    embedding_provider: Literal["fastembed", "fake"] = "fastembed"
    embedding_cache_dir: str | None = None

    # LangSmith (tracing is off when the key is missing)
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = "researchpilot-dev"

    # Pipeline switches
    pipeline_version: Literal["v1", "v2"] = "v2"
    verify_enabled: bool = True

    # Quotas and chat
    reports_per_day: int = Field(default=3, gt=0)
    chat_msgs_per_day: int = Field(default=50, gt=0)
    analyses_per_day: int = Field(default=10, gt=0)
    feedback_per_report: int = Field(default=10, gt=0)
    # Global daily budget of LLM calls across all users; empty = no limit. New jobs are refused
    # once it's spent, instead of failing halfway (plan: "Abuse and cost").
    llm_calls_per_day: int | None = Field(default=None, gt=0)
    chat_min_score: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        errors: list[str] = []

        if self.env == "prod":
            errors += self._prod_errors()
        elif self.jwt_secret is None:
            # Dev/test only: a random per-process secret. Sessions reset on restart,
            # and no secret value is ever written into the code.
            self.jwt_secret = SecretStr(secrets.token_urlsafe(48))

        for name in (self.llm_provider, self.llm_fallback_provider):
            if name and name != "fake":
                errors += self._missing_key(name, _LLM_KEY_FIELD.get(name), "LLM")
        if self.llm_provider != "fake" and not (self.model_fast and self.model_strong):
            errors.append(
                f"LLM_PROVIDER={self.llm_provider} needs MODEL_FAST and MODEL_STRONG in .env"
            )
        if self.llm_fallback_provider == self.llm_provider:
            errors.append("LLM_FALLBACK_PROVIDER must differ from LLM_PROVIDER")
        elif self.llm_fallback_provider not in (None, "fake") and not (
            self.fallback_model_fast and self.fallback_model_strong
        ):
            errors.append(
                f"LLM_FALLBACK_PROVIDER={self.llm_fallback_provider} needs FALLBACK_MODEL_FAST "
                "and FALLBACK_MODEL_STRONG in .env"
            )

        errors += self._missing_key(
            self.search_provider, _SEARCH_KEY_FIELD.get(self.search_provider), "search"
        )

        if errors:
            raise ValueError("Invalid configuration: " + "; ".join(errors))
        return self

    def _prod_errors(self) -> list[str]:
        errors: list[str] = []
        secret = self.jwt_secret.get_secret_value() if self.jwt_secret else ""
        if not secret:
            errors.append("JWT_SECRET is required when ENV=prod")
        elif secret.lower() in _PLACEHOLDER_SECRETS or len(secret) < _MIN_JWT_SECRET_LENGTH:
            errors.append(
                f"JWT_SECRET must be a random value of at least {_MIN_JWT_SECRET_LENGTH} characters"
            )
        if "fake" in (
            self.llm_provider,
            self.llm_fallback_provider,
            self.search_provider,
            self.embedding_provider,
        ):
            errors.append("fake LLM/search/embedding providers are not allowed when ENV=prod")
        return errors

    def rate_limits(self, provider: str) -> tuple[int | None, int | None]:
        """(requests per minute, tokens per minute) for an LLM provider; None means no limit."""
        return {
            "groq": (self.groq_rpm, self.groq_tpm),
            "gemini": (self.gemini_rpm, self.gemini_tpm),
        }.get(provider, (None, None))

    def api_keys(self, provider: str) -> list[str]:
        """Every key for a provider: its `*_API_KEY` first, then the comma-separated extras
        (`*_API_KEYS`), without blanks or duplicates. Empty when it has none."""
        fields = {
            "groq": (self.groq_api_key, self.groq_api_keys),
            "gemini": (self.google_api_key, self.google_api_keys),
            "tavily": (self.tavily_api_key, self.tavily_api_keys),
        }.get(provider, (None, None))
        raw: list[str] = []
        if fields[0] is not None:
            raw.append(fields[0].get_secret_value())
        if fields[1] is not None:
            raw += fields[1].get_secret_value().split(",")
        return list(dict.fromkeys(k.strip() for k in raw if k.strip()))

    def _missing_key(self, provider: str, key_field: str | None, kind: str) -> list[str]:
        if key_field is None or getattr(self, key_field) is not None:
            return []
        return [f"{kind} provider '{provider}' needs {key_field.upper()} in .env"]


@lru_cache
def get_settings() -> Settings:
    """The process-wide settings. Tests build `Settings(_env_file=None, ...)` directly instead."""
    return Settings()
