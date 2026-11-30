"""Fixtures for tests against a real Postgres + pgvector (RP-4).

The migrated `engine` fixture lives in tests/conftest.py, so API tests can use it too.
"""

from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine


@pytest.fixture
def conn(engine: Engine) -> Iterator[Connection]:
    """A connection whose work is rolled back after each test."""
    with engine.connect() as connection:
        transaction = connection.begin()
        yield connection
        transaction.rollback()
