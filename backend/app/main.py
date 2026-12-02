"""FastAPI app shell (RP-22): lifespan resources, health/readiness, request ids and errors.

- Lifespan opens the database engine (and a session factory on it), the LangGraph Postgres
  checkpointer (creating its tables with `setup()`), a Redis client, the run event bus and the
  worker job queue (arq, on the same Redis connections), and closes them on shutdown. They live
  on `app.state`, with the settings. The checkpointer loads research checkpoints back with the
  research graph's serializer (the reports API reads paused reports' outline and question).
  The chat graph (RP-42 runs it inline) gets its own saver on the same connection pool, with the
  chat graph's serializer.
- Lifespan first configures LangSmith tracing (on only with a key), as the worker does, so
  the inline chat graph's runs are traced too (RP-67).
- `/api/health` is liveness only; `/api/ready` pings Postgres and Redis and returns 503 when
  either is down.
- Every request gets an id (a valid incoming `X-Request-ID`, or a new one). It is echoed in the
  `X-Request-ID` response header, attached to every log line, and returned in error bodies.
- Every error body is `{error, request_id}`. Unhandled exceptions are logged server-side with
  their traceback; the client only sees a generic message.
- Every response carries a strict CSP, X-Frame-Options and X-Content-Type-Options (RP-49).
  `/docs` and `/redoc` are disabled: nothing in the app uses them, and leaving them out lets the
  CSP be `default-src 'none'` with nothing left for it to break.
"""

import asyncio
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from http import HTTPStatus

import redis.asyncio as aioredis
from arq.connections import ArqRedis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.agents.chat.graph import build_chat_graph, chat_checkpoint_serde
from app.agents.research.state import checkpoint_serde
from app.api import routes_analysis, routes_chat, routes_events, routes_kb, routes_reports
from app.config import Settings, get_settings
from app.db.session import open_checkpointer
from app.events.bus import EventBus
from app.logs import configure_logging, request_id_var
from app.observability import configure_tracing
from app.quota import QuotaExceeded, ReportNotFound
from app.schemas.system import ErrorBody, Health, QuotaErrorBody, Readiness
from app.worker.queue import ArqJobQueue

logger = logging.getLogger("app")
access_logger = logging.getLogger("app.access")

READY_TIMEOUT_S = 2.0
_REDIS_TIMEOUT_S = 1.0
# Incoming ids are echoed into headers and logs, so only short, plain ids are accepted.
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def error_response(
    status_code: int, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = ErrorBody(error=message, request_id=request_id_var.get())
    return JSONResponse(body.model_dump(), status_code=status_code, headers=headers)


class RequestContextMiddleware:
    """Assigns the request id, writes one access log line, and turns any unhandled exception
    into a generic 500. Pure ASGI (not BaseHTTPMiddleware), so streamed responses (SSE) pass
    through untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id")
        valid = incoming is not None and _VALID_REQUEST_ID.fullmatch(incoming)
        request_id = incoming if valid else uuid.uuid4().hex
        token = request_id_var.set(request_id)
        status = 500
        started = False
        start = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status, started
            if message["type"] == "http.response.start":
                started = True
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            logger.exception("Unhandled error")
            if started:
                raise  # too late to send an error body; let the server drop the connection
            await error_response(500, "Internal server error")(scope, receive, send_with_id)
        finally:
            # The path only: query strings can carry user input.
            access_logger.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                },
            )
            request_id_var.reset(token)


_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}


class SecurityHeadersMiddleware:
    """Adds static security headers to every HTTP response (RP-49). Pure ASGI (not
    BaseHTTPMiddleware), so streamed responses (SSE) pass through untouched. Headers only; no
    CORS, no HSTS (no TLS locally)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    message = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
    return error_response(exc.status_code, message, headers=exc.headers)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    return error_response(422, "Invalid request")


async def _not_found(request: Request, exc: Exception) -> JSONResponse:
    """Missing and someone else's resources look the same (Contract 3: 404, not 403)."""
    return error_response(404, "Not found")


async def _quota_exceeded(request: Request, exc: QuotaExceeded) -> JSONResponse:
    """429 with when the limit resets, as a body field and a standard Retry-After header."""
    body = QuotaErrorBody(error=exc.message, request_id=request_id_var.get(), reset_at=exc.reset_at)
    headers = {}
    if exc.reset_at is not None:
        seconds = (exc.reset_at - datetime.now(UTC)).total_seconds()
        headers["Retry-After"] = str(max(1, math.ceil(seconds)))
    return JSONResponse(body.model_dump(mode="json"), status_code=429, headers=headers)


async def _check(name: str, probe: Awaitable[object]) -> str:
    try:
        async with asyncio.timeout(READY_TIMEOUT_S):
            await probe
    except Exception as exc:
        # The exception type only: messages can contain connection URLs with passwords.
        logger.warning("Readiness check %s failed (%s)", name, type(exc).__name__)
        return "unavailable"
    return "ok"


async def _ping_db(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Settings are read at startup (from env/.env unless passed in)."""
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or get_settings()
        # Before any graph is built or run: chat turns run inline here and are traced (RP-67).
        configure_tracing(cfg)
        engine = create_async_engine(cfg.database_url, pool_pre_ping=True)
        redis = aioredis.Redis.from_url(
            cfg.redis_url,
            socket_timeout=_REDIS_TIMEOUT_S,
            socket_connect_timeout=_REDIS_TIMEOUT_S,
        )
        try:
            async with open_checkpointer(
                cfg.database_url, serde=checkpoint_serde()
            ) as checkpointer:
                sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
                app.state.settings = cfg
                app.state.engine = engine
                app.state.sessionmaker = sessionmaker
                app.state.redis = redis
                app.state.events = EventBus(sessionmaker, redis)
                app.state.checkpointer = checkpointer
                app.state.chat_graph = build_chat_graph(
                    AsyncPostgresSaver(checkpointer.conn, serde=chat_checkpoint_serde())
                )
                # Shares the Redis client's connection pool (closed with the client).
                app.state.jobs = ArqJobQueue(ArqRedis(connection_pool=redis.connection_pool))
                logger.info("API started", extra={"env": cfg.env})
                yield
        finally:
            await redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="ResearchPilot API",
        version="0.1.0",
        lifespan=lifespan,
        # Interactive docs are a dev convenience the app itself never uses (the web client's
        # types come from scripts/export_openapi.py calling app.openapi() directly), and
        # disabling them lets the CSP below be maximally strict (RP-49).
        docs_url=None,
        redoc_url=None,
        # Every error, validation errors included, has the ErrorBody shape.
        responses={
            "default": {"model": ErrorBody, "description": "Error"},
            429: {"model": QuotaErrorBody, "description": "A quota is used up"},
        },
    )
    app.add_middleware(RequestContextMiddleware)
    # Outermost, so its headers apply even to RequestContextMiddleware's own 500 fallback body.
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(QuotaExceeded, _quota_exceeded)
    app.add_exception_handler(ReportNotFound, _not_found)
    app.include_router(routes_events.router)
    app.include_router(routes_reports.router)
    app.include_router(routes_analysis.router)
    app.include_router(routes_kb.router)
    app.include_router(routes_chat.router)

    @app.get("/api/health", response_model=Health, tags=["system"])
    async def health() -> Health:
        """Liveness: the process is up. Touches no dependency."""
        return Health()

    @app.get(
        "/api/ready",
        response_model=Readiness,
        responses={503: {"model": Readiness}},
        tags=["system"],
    )
    async def ready(request: Request) -> JSONResponse:
        """Readiness: Postgres and Redis both answer. 503 when either is down."""
        state = request.app.state
        database, redis_status = await asyncio.gather(
            _check("database", _ping_db(state.engine)),
            _check("redis", state.redis.ping()),
        )
        ok = database == redis_status == "ok"
        body = Readiness(
            status="ok" if ok else "unavailable", database=database, redis=redis_status
        )
        return JSONResponse(body.model_dump(), status_code=200 if ok else 503)

    return app


app = create_app()
