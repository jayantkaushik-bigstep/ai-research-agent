"""Row builders and the test-database guard shared by the DB tests (RP-4)."""

import uuid

from sqlalchemy import Connection, insert
from sqlalchemy.engine import make_url

from app.db.models import PipelineVersion, Report, ReportStatus, Section, Source, User


def assert_is_test_database(url: str) -> None:
    """Refuse to run destructive tests against anything that isn't clearly a test database."""
    name = make_url(url).database or ""
    if "test" not in name:
        raise RuntimeError(f"Refusing to run DB tests: database {name!r} is not a test database")


def add_user(
    conn: Connection, email: str | None = None, *, user_id: uuid.UUID | None = None
) -> uuid.UUID:
    email = email or f"user-{uuid.uuid4().hex[:8]}@example.test"
    values = {"email": email, "password_hash": "not-a-real-hash"}
    if user_id is not None:
        values["id"] = user_id
    return conn.execute(insert(User).values(**values).returning(User.id)).scalar_one()


def add_report(
    conn: Connection,
    user_id: uuid.UUID,
    *,
    status: ReportStatus = ReportStatus.queued,
    topic: str = "Electric two-wheelers in India",
) -> uuid.UUID:
    return conn.execute(
        insert(Report)
        .values(
            user_id=user_id,
            topic=topic,
            thread_id=uuid.uuid4().hex,
            pipeline_version=PipelineVersion.v2,
            status=status,
        )
        .returning(Report.id)
    ).scalar_one()


def add_section(
    conn: Connection,
    report_id: uuid.UUID,
    position: int = 0,
    *,
    content: str = "",
    version: int = 1,
) -> uuid.UUID:
    return conn.execute(
        insert(Section)
        .values(
            report_id=report_id,
            position=position,
            title=f"Section {position}",
            content=content,
            version=version,
        )
        .returning(Section.id)
    ).scalar_one()


def add_source(
    conn: Connection,
    report_id: uuid.UUID,
    *,
    label: str | None = "S1",
    url: str | None = None,
    fetched_ok: bool = True,
) -> uuid.UUID:
    return conn.execute(
        insert(Source)
        .values(
            report_id=report_id,
            label=label,
            url=url or f"https://example.test/{uuid.uuid4().hex[:8]}",
            domain="example.test",
            fetched_ok=fetched_ok,
        )
        .returning(Source.id)
    ).scalar_one()
