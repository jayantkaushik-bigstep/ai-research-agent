"""LangSmith tracing setup and run metadata (RP-8). Never contacts LangSmith."""

import json
import os
import uuid

import langsmith
import pytest
from langchain_core.tracers.context import _tracing_v2_is_enabled
from langsmith import utils as langsmith_utils

from app.config import Settings
from app.observability import APP_TAG, configure_tracing, run_config, user_hash

USER = uuid.UUID("11111111-2222-3333-4444-555555555555")
REPORT = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
SECRET = "test-jwt-secret-" + "x" * 40


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """A private copy of os.environ, and langsmith's global switch reset before and after, so
    configure_tracing can't leak between tests (API startup calls it too, RP-67)."""
    copy = dict(os.environ)
    monkeypatch.setattr(os, "environ", copy)
    langsmith.configure(enabled=None)
    langsmith_utils.get_env_var.cache_clear()
    yield copy
    langsmith.configure(enabled=None)  # back to "decide from the environment"
    langsmith_utils.get_env_var.cache_clear()


def tracing_enabled() -> bool:
    """What LangChain itself decides, which is what actually sends traces."""
    langsmith_utils.get_env_var.cache_clear()
    return bool(_tracing_v2_is_enabled()) or bool(langsmith_utils.tracing_is_enabled())


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, jwt_secret=SECRET, **overrides)


@pytest.mark.parametrize(
    "leftovers",
    [
        {"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "stale-key"},
        {"LANGCHAIN_TRACING_V2": "true", "LANGCHAIN_API_KEY": "stale-key"},  # legacy names
        {"LANGSMITH_TRACING_V2": "true", "LANGSMITH_API_KEY": "stale-key"},
    ],
)
def test_tracing_is_off_without_a_key(env: dict[str, str], leftovers: dict[str, str]) -> None:
    settings = make()  # no key configured
    env.update(leftovers)  # e.g. left over in a developer's shell
    assert tracing_enabled() is True  # the leftovers really would switch tracing on...
    assert configure_tracing(settings) is False
    assert tracing_enabled() is False  # ...and configure_tracing really switches it off
    assert not {"LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2"} & env.keys()


def test_tracing_is_on_with_a_key(env: dict[str, str]) -> None:
    on = configure_tracing(make(langsmith_api_key="test-ls-key", langsmith_project="rp-test"))
    assert on is True
    assert tracing_enabled() is True
    assert (env["LANGSMITH_TRACING"], env["LANGSMITH_API_KEY"], env["LANGSMITH_PROJECT"]) == (
        "true",
        "test-ls-key",
        "rp-test",
    )


def test_user_hash_is_stable_keyed_and_short() -> None:
    first = user_hash(USER, make())
    assert first == user_hash(USER, make())
    assert len(first) == 16 and int(first, 16) >= 0
    assert first != user_hash(uuid.uuid4(), make())
    other_secret = Settings(_env_file=None, jwt_secret="another-secret-" + "y" * 40)
    assert first != user_hash(USER, other_secret)  # can't be recomputed without the secret
    assert str(USER) not in first and USER.hex not in first


@pytest.mark.parametrize("bad", ["alice@example.test", str(USER), 42])
def test_user_hash_rejects_anything_but_a_uuid(bad: object) -> None:
    with pytest.raises(TypeError, match="never an email"):
        user_hash(bad, make())  # type: ignore[arg-type]


def test_run_config_has_filterable_tags_and_no_personal_data() -> None:
    config = run_config(
        REPORT, USER, "v2", run_name="research", extra_tags=["eval"], settings=make()
    )
    assert config["tags"] == [APP_TAG, "pipeline:v2", "eval"]
    assert config["metadata"] == {
        "report_id": str(REPORT),
        "user_hash": user_hash(USER, make()),
        "pipeline_version": "v2",
    }
    assert config["run_name"] == "research"
    dumped = json.dumps(config)
    assert "@" not in dumped
    assert str(USER) not in dumped and USER.hex not in dumped
    assert "run_name" not in run_config(REPORT, USER, "v1", settings=make())
