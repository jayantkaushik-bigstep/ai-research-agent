"""uvicorn event loop factory for native Windows (RP-55).

uvicorn 0.36+ picks its event loop by passing an explicit `loop_factory` to `asyncio.run`
(`uvicorn.loops.asyncio.asyncio_loop_factory` returns `asyncio.ProactorEventLoop` outright on
`win32`), bypassing whatever `asyncio.set_event_loop_policy` the app itself sets (the fix in
`app/config.py`, which covers every other entrypoint: arq, alembic, the test suite). psycopg
3's async mode refuses that loop with `psycopg.InterfaceError`.

`--loop app.winloop:loop_factory` points uvicorn here instead. Off Windows this defers to
uvicorn's own `auto_loop_factory` (uvloop when available, else asyncio), so it's safe to pass
unconditionally regardless of the host platform.
"""

import asyncio
import sys


def _use_selector_event_loop(platform: str) -> bool:
    return platform == "win32"


def loop_factory() -> asyncio.AbstractEventLoop:
    if _use_selector_event_loop(sys.platform):
        return asyncio.SelectorEventLoop()
    from uvicorn.loops.auto import auto_loop_factory

    return auto_loop_factory(use_subprocess=False)()
