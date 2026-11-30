"""LangSmith tracing setup and per-run metadata (RP-8).

- `configure_tracing()` turns LangSmith tracing on only when `LANGSMITH_API_KEY` is set in
  settings, and explicitly off otherwise. Environment variables alone aren't enough: langsmith
  also honours the legacy `LANGCHAIN_TRACING_V2` / `LANGCHAIN_API_KEY` names and caches what it
  read. So the legacy names are removed, the cache is cleared, and the decision is set with
  `langsmith.configure(enabled=...)`, which overrides the environment. Call it once at API and
  worker startup, before any graph runs.
- `run_config()` builds the `config` passed to `graph.ainvoke(...)`: tags and metadata that let
  runs be filtered and compared in LangSmith (by report and pipeline version).
- `LlmCallCounter` is a callback that counts a run's LLM calls, for the global LLM budget
  (`app.quota.record_llm_calls`). The worker's jobs and the chat API (RP-42) use it.

Privacy (CLAUDE.md Contract 6): traces carry a keyed hash of the user id, never an email or the
raw id. The hash is an HMAC keyed by the app secret, so it can't be matched back to database ids
by anyone holding only the traces. It is stable only while `JWT_SECRET` is: in dev without one,
each process gets a random secret (so API and worker hashes differ), and rotating the secret
re-keys every hash.
"""

import hashlib
import hmac
import os
import uuid
from typing import Any

import langsmith
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableConfig
from langsmith import utils as langsmith_utils

from app.config import Settings, get_settings

APP_TAG = "researchpilot"
_USER_HASH_LEN = 16
# Legacy and alternate names langsmith still reads; any of them could switch tracing on.
_LEGACY_TRACING_ENV = (
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_API_KEY",
    "LANGCHAIN_PROJECT",
)


def configure_tracing(settings: Settings | None = None) -> bool:
    """Turn LangSmith tracing on or off from settings. Returns whether tracing is on."""
    s = settings or get_settings()
    on = s.langsmith_api_key is not None
    for name in _LEGACY_TRACING_ENV:
        os.environ.pop(name, None)
    os.environ["LANGSMITH_TRACING"] = "true" if on else "false"
    if on:
        os.environ["LANGSMITH_API_KEY"] = s.langsmith_api_key.get_secret_value()
        os.environ["LANGSMITH_PROJECT"] = s.langsmith_project
    else:
        os.environ.pop("LANGSMITH_API_KEY", None)
    langsmith_utils.get_env_var.cache_clear()  # langsmith caches environment lookups
    langsmith.configure(enabled=on, project_name=s.langsmith_project if on else None)
    return on


def user_hash(user_id: uuid.UUID, settings: Settings | None = None) -> str:
    """Stable pseudonymous id for traces: HMAC-SHA256 of the user id, keyed by the app secret."""
    if not isinstance(user_id, uuid.UUID):  # an email or any other string is a bug
        raise TypeError("user_hash takes the user's UUID, never an email or free text")
    s = settings or get_settings()
    if s.jwt_secret is None:  # Settings always provides one (random in dev); never hash unkeyed
        raise RuntimeError("JWT_SECRET is needed to pseudonymise user ids for tracing")
    key = s.jwt_secret.get_secret_value().encode()
    digest = hmac.new(key, b"langsmith-user:" + user_id.bytes, hashlib.sha256).hexdigest()
    return digest[:_USER_HASH_LEN]


def run_config(
    report_id: uuid.UUID,
    user_id: uuid.UUID,
    pipeline_version: str,
    *,
    run_name: str | None = None,
    extra_tags: list[str] | None = None,
    settings: Settings | None = None,
) -> RunnableConfig:
    """Tags and metadata for one graph run (research, analysis or chat)."""
    metadata: dict[str, Any] = {
        "report_id": str(report_id),
        "user_hash": user_hash(user_id, settings),
        "pipeline_version": pipeline_version,
    }
    config: RunnableConfig = {
        "tags": [APP_TAG, f"pipeline:{pipeline_version}", *(extra_tags or [])],
        "metadata": metadata,
    }
    if run_name:
        config["run_name"] = run_name
    return config


class LlmCallCounter(BaseCallbackHandler):
    """Counts LLM calls (every model attempt, fallbacks included) made under one run config."""

    run_inline = True  # a plain counter: no need for a thread per callback

    def __init__(self) -> None:
        self.calls = 0

    def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1

    def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1
