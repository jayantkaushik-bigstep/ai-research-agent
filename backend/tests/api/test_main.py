"""App shell (RP-22): health, readiness, request ids, error bodies, JSON logs, OpenAPI export.

Readiness tests start the real lifespan against the throwaway test Postgres + Redis
(`make test-deps`); "down" is a closed local port, so nothing leaves the machine.
"""

import json
import logging
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langsmith import utils as langsmith_utils
from sqlalchemy.ext.asyncio import create_async_engine

from app import main as app_main
from app.config import Settings
from app.logs import JsonFormatter
from app.main import create_app
from app.observability import configure_tracing
from app.quota import QuotaExceeded, ReportNotFound, next_reset

BACKEND_DIR = Path(__file__).resolve().parents[2]
CLOSED_PORT = 1  # nothing listens here: connections are refused at once


def _settings(database_url: str, redis_url: str) -> Settings:
    return Settings(_env_file=None, env="test", database_url=database_url, redis_url=redis_url)


@pytest.fixture
def client(database_url: str, redis_url: str) -> Iterator[TestClient]:
    """The app with its lifespan running against the test Postgres + Redis."""
    with TestClient(create_app(_settings(database_url, redis_url))) as c:
        yield c


def _boom_app() -> FastAPI:
    app = create_app()  # no lifespan needed: TestClient without `with` doesn't start it

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret detail that must not reach the client")

    @app.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"item_id": item_id}

    @app.get("/reports/{report_id}/missing")
    async def missing(report_id: str) -> None:
        raise ReportNotFound(report_id)

    @app.get("/quota/{kind}")
    async def over_quota(kind: str) -> None:
        reset = next_reset() if kind == "reports" else None
        raise QuotaExceeded(kind, 3, reset)  # type: ignore[arg-type]

    return app


def test_health_touches_no_dependency() -> None:
    response = TestClient(create_app()).get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_when_db_and_redis_are_up(
    database_url: str, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Startup configures tracing with the app's settings (RP-67: inline chat turns are traced),
    # through the real function, so with no LangSmith key in test settings it stays off.
    calls: list[Settings] = []

    def spy(settings: Settings) -> bool:
        calls.append(settings)
        return configure_tracing(settings)

    monkeypatch.setattr(app_main, "configure_tracing", spy)
    settings = _settings(database_url, redis_url)
    with TestClient(create_app(settings)) as client:
        assert calls == [settings]
        assert langsmith_utils.tracing_is_enabled() is False
        response = client.get("/api/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "redis": "ok"}


def test_ready_is_503_when_redis_is_down(database_url: str) -> None:
    settings = _settings(database_url, f"redis://127.0.0.1:{CLOSED_PORT}/0")
    with TestClient(create_app(settings)) as c:
        response = c.get("/api/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "ok", "redis": "unavailable"}


def test_ready_is_503_when_db_is_down(client: TestClient) -> None:
    # Startup needs the database (checkpoint tables), so simulate it going away afterwards.
    client.app.state.engine = create_async_engine(  # type: ignore[attr-defined]
        f"postgresql+psycopg://nobody:nothing@127.0.0.1:{CLOSED_PORT}/researchpilot_test"
    )
    response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable", "redis": "ok"}


def test_unhandled_error_hides_details_and_returns_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR, logger="app"):
        response = TestClient(_boom_app()).get("/boom")

    assert response.status_code == 500
    body = response.json()
    assert body == {"error": "Internal server error", "request_id": body["request_id"]}
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert "secret detail" not in response.text
    assert "Traceback" not in response.text
    # The traceback goes to the server log instead, tagged with the same id.
    [record] = [r for r in caplog.records if r.getMessage() == "Unhandled error"]
    assert record.exc_info is not None
    assert record.request_id == body["request_id"]


@pytest.mark.parametrize(
    ("path", "status", "error"),
    [
        ("/nope", 404, "Not Found"),
        ("/items/not-a-number", 422, "Invalid request"),
        ("/docs", 404, "Not Found"),
        ("/redoc", 404, "Not Found"),
    ],
)
def test_http_errors_use_the_error_body(path: str, status: int, error: str) -> None:
    response = TestClient(_boom_app()).get(path)
    assert response.status_code == status
    assert response.json() == {"error": error, "request_id": response.headers["X-Request-ID"]}


def test_security_headers_are_set_on_every_response() -> None:
    response = TestClient(create_app()).get("/api/health")
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    ("incoming", "echoed"),
    [
        ("abc-123.DEF_4", True),
        ("has spaces", False),
        ("x" * 65, False),
        ("<script>", False),
    ],
)
def test_request_id_is_echoed_only_when_safe(incoming: str, echoed: bool) -> None:
    response = TestClient(create_app()).get("/api/health", headers={"X-Request-ID": incoming})
    request_id = response.headers["X-Request-ID"]
    assert (request_id == incoming) is echoed
    if not echoed:
        assert len(request_id) == 32  # a fresh uuid4 hex


def test_access_log_is_json_with_request_id(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="app.access"):
        TestClient(create_app()).get(
            "/api/health?email=a@example.test", headers={"X-Request-ID": "req-1"}
        )

    [record] = [r for r in caplog.records if r.name == "app.access"]
    line = json.loads(JsonFormatter().format(record))
    assert line["request_id"] == "req-1"
    assert line["message"] == "request"
    assert (line["method"], line["path"], line["status"]) == ("GET", "/api/health", 200)
    assert "example.test" not in json.dumps(line)  # query strings are not logged


def test_export_openapi_writes_the_schema(tmp_path: Path) -> None:
    out = tmp_path / "openapi.json"
    subprocess.run(  # noqa: S603 (fixed arguments, our own script)
        [sys.executable, "scripts/export_openapi.py", str(out)], cwd=BACKEND_DIR, check=True
    )
    schema = json.loads(out.read_text())
    assert {"/api/health", "/api/ready"} <= set(schema["paths"])
    assert "ErrorBody" in schema["components"]["schemas"]


def test_quota_exceeded_is_429_with_reset_at_and_retry_after() -> None:
    client = TestClient(_boom_app())
    before = next_reset()
    daily = client.get("/quota/reports", headers={"X-Request-ID": "req-quota-1"})
    assert daily.status_code == 429
    body = daily.json()
    assert body["error"] == "Daily report limit reached"
    assert body["request_id"] == "req-quota-1"
    reset_at = datetime.fromisoformat(body["reset_at"])
    assert reset_at in {before, next_reset()}  # either side of a UTC midnight
    retry_after = int(daily.headers["retry-after"])
    assert 1 <= retry_after <= 86_400

    per_report = client.get("/quota/feedback")
    assert per_report.status_code == 429
    assert per_report.json()["reset_at"] is None
    assert "retry-after" not in per_report.headers


def test_report_not_found_is_a_plain_404() -> None:
    response = TestClient(_boom_app()).get("/reports/abc/missing")
    assert response.status_code == 404
    assert response.json()["error"] == "Not found"


def test_openapi_documents_the_quota_error_body() -> None:
    schema = create_app().openapi()
    assert "reset_at" in schema["components"]["schemas"]["QuotaErrorBody"]["properties"]
