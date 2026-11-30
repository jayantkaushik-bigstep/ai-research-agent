"""Smoke test: the app package and its boundary packages import cleanly (RP-1)."""

import importlib

import pytest


@pytest.mark.parametrize(
    "module",
    [
        "app",
        "app.config",
        "app.observability",
        "app.providers.embeddings",
        "app.db.base",
        "app.db.models",
        "app.db.session",
        "app.api",
        "app.logs",
        "app.main",
        "app.schemas.system",
        "app.agents",
        "app.agents.research",
        "app.agents.research.nodes",
    ],
)
def test_package_imports(module: str) -> None:
    assert importlib.import_module(module) is not None
