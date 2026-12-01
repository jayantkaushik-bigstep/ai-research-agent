"""uvicorn's Windows-safe loop factory (RP-55): see app/winloop.py for why this exists."""

import asyncio

import pytest

from app import winloop


def test_selector_event_loop_chosen_for_win32() -> None:
    assert winloop._use_selector_event_loop("win32") is True


@pytest.mark.parametrize("platform", ["linux", "darwin", "cygwin"])
def test_uvicorns_own_loop_choice_kept_elsewhere(platform: str) -> None:
    assert winloop._use_selector_event_loop(platform) is False


def test_loop_factory_builds_a_selector_loop_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(winloop, "_use_selector_event_loop", lambda platform: True)
    loop = winloop.loop_factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()


def test_loop_factory_delegates_to_uvicorn_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(winloop, "_use_selector_event_loop", lambda platform: False)
    sentinel = object()
    monkeypatch.setattr(
        "uvicorn.loops.auto.auto_loop_factory", lambda use_subprocess: lambda: sentinel
    )
    assert winloop.loop_factory() is sentinel
