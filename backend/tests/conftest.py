"""Fixtures for every backend test."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine

from app.config import Settings
from tests.db.factories import assert_is_test_database

BACKEND_DIR = Path(__file__).resolve().parents[1]

# LangChain reads these straight from the environment, so a developer's shell could otherwise
# send test traces to LangSmith (testing rules: LangSmith is mocked, tests are hermetic).
_TRACING_ENV = (
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_API_KEY",
    "LANGCHAIN_API_KEY",
    "LANGSMITH_ENDPOINT",
    "LANGCHAIN_ENDPOINT",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove real settings (keys, provider choices) and tracing switches from the environment
    for every test, so no test depends on a developer's shell or reaches a live service."""
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    for name in _TRACING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")


@pytest.fixture(scope="session")
def redis_url() -> str:
    """The throwaway test Redis (`make test-deps`). Tests use random key prefixes only."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.fail(
            "TEST_REDIS_URL is not set. Run `make test-deps`, then `make test`.", pytrace=False
        )
    return url


@pytest.fixture(scope="session")
def database_url() -> str:
    """The throwaway test database (`make test-deps`). Must be named like a test database,
    because the DB tests drop every table."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail(
            "TEST_DATABASE_URL is not set. Run `make test-deps`, then `make test`.", pytrace=False
        )
    assert_is_test_database(url)
    return url


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def engine(alembic_config: Config, database_url: str) -> Iterator[Engine]:
    """A freshly migrated database for the whole session (production schema path: Alembic
    migrations and psycopg 3, never `create_all` or SQLite)."""
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    eng = create_engine(database_url)
    yield eng
    eng.dispose()
