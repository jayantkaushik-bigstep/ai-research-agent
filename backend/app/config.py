"""Application settings, loaded from environment variables and the repo-root `.env` (RP-2).

Model names, provider choices, quotas and pipeline switches live in `.env`, never in code.
Startup fails fast with a clear message when the configuration can't work, and error
messages never include the submitted values, so secrets don't leak into logs.
"""

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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
    database_url: str = (
        "postgresql+psycopg://researchpilot:researchpilot@localhost:5432/researchpilot"
    )
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: SecretStr | None = None
    allowed_origin: str = "http://localhost:5173"

    # LLM
    llm_provider: LLMProvider = "fake"
    llm_fallback_provider: LLMProvider | None = None
    model_fast: str | None = None
    model_strong: str | None = None
    groq_api_key: SecretStr | None = None
    google_api_key: SecretStr | None = None

    # Search
    search_provider: SearchProvider = "fake"
    tavily_api_key: SecretStr | None = None

    # LangSmith (tracing is off when the key is missing)
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = "researchpilot-dev"

    # Pipeline switches
    pipeline_version: Literal["v1", "v2"] = "v2"
    verify_enabled: bool = True

    # Quotas and chat
    reports_per_day: int = Field(default=3, gt=0)
    chat_msgs_per_day: int = Field(default=50, gt=0)
    feedback_per_report: int = Field(default=10, gt=0)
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
        if self.llm_provider == "fake" or self.search_provider == "fake":
            errors.append("fake LLM/search providers are not allowed when ENV=prod")
        return errors

    def _missing_key(self, provider: str, key_field: str | None, kind: str) -> list[str]:
        if key_field is None or getattr(self, key_field) is not None:
            return []
        return [f"{kind} provider '{provider}' needs {key_field.upper()} in .env"]


@lru_cache
def get_settings() -> Settings:
    """The process-wide settings. Tests build `Settings(_env_file=None, ...)` directly instead."""
    return Settings()
