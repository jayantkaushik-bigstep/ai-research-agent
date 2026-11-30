"""Database-level guarantees (RP-4): uniqueness, Contract 1 at the DB layer, cascades."""

import uuid

import pytest
from sqlalchemy import Connection, Table, delete, func, insert, select, text, update
from sqlalchemy.exc import DataError, IntegrityError, StatementError

from app.db.models import (
    EMBEDDING_DIM,
    Analysis,
    ChatMessage,
    ChatRole,
    ChatSession,
    Claim,
    KbChunk,
    Report,
    RunEvent,
    Section,
    SectionSource,
    SectionVersion,
    Source,
    Usage,
    User,
)
from tests.db.factories import (
    add_report,
    add_section,
    add_source,
    add_user,
    assert_is_test_database,
)


def _count(conn: Connection, table: Table, **where: object) -> int:
    stmt = select(func.count()).select_from(table)
    for column, value in where.items():
        stmt = stmt.where(table.c[column] == value)
    return conn.execute(stmt).scalar_one()


def test_email_is_unique_case_insensitively(conn: Connection) -> None:
    add_user(conn, "Alice@Example.test")
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_user(conn, "alice@example.TEST")


def test_source_label_and_url_unique_per_report(conn: Connection) -> None:
    report = add_report(conn, add_user(conn))
    add_source(conn, report, label="S1", url="https://example.test/a")
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_source(conn, report, label="S1", url="https://example.test/b")
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_source(conn, report, label="S2", url="https://example.test/a")
    # Same label in another report is fine, and so are many unlabelled (uncited) sources.
    add_source(conn, add_report(conn, add_user(conn)), label="S1")
    add_source(conn, report, label=None)
    add_source(conn, report, label=None)


@pytest.mark.parametrize("label", ["S0", "s1", "S", "S01", "Source1", "1"])
def test_source_label_format(conn: Connection, label: str) -> None:
    report = add_report(conn, add_user(conn))
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_source(conn, report, label=label)


def test_only_fetched_sources_can_be_labelled(conn: Connection) -> None:
    """Contract 1 at the DB layer: a page that failed to fetch can never be cited."""
    report = add_report(conn, add_user(conn))
    add_source(conn, report, label=None, fetched_ok=False)
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_source(conn, report, label="S1", fetched_ok=False)


def test_section_positions_can_be_swapped_in_one_transaction(conn: Connection) -> None:
    report = add_report(conn, add_user(conn))
    first, second = add_section(conn, report, 0), add_section(conn, report, 1)
    conn.execute(update(Section).where(Section.id == first).values(position=1))
    conn.execute(update(Section).where(Section.id == second).values(position=0))
    conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))  # check the deferred constraint now


def test_duplicate_section_position_rejected(conn: Connection) -> None:
    report = add_report(conn, add_user(conn))
    add_section(conn, report, 0)
    with pytest.raises(IntegrityError), conn.begin_nested():
        add_section(conn, report, 0)
        conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_embedding_dimension_enforced(conn: Connection) -> None:
    report = add_report(conn, add_user(conn))
    section = add_section(conn, report)
    row = {"report_id": report, "section_id": section, "content": "chunk"}
    conn.execute(insert(KbChunk).values(**row, embedding=[0.1] * EMBEDDING_DIM))
    with pytest.raises(DataError), conn.begin_nested():
        conn.execute(insert(KbChunk).values(**row, embedding=[0.1] * (EMBEDDING_DIM - 1)))


def test_invalid_status_rejected(conn: Connection) -> None:
    report = add_report(conn, add_user(conn))
    with pytest.raises((IntegrityError, StatementError)), conn.begin_nested():
        conn.execute(text("UPDATE reports SET status = 'archived' WHERE id = :id"), {"id": report})


def test_deleting_a_report_removes_everything_under_it(conn: Connection) -> None:
    user = add_user(conn)
    report, other_report = add_report(conn, user), add_report(conn, user)
    section = add_section(conn, report)
    source = add_source(conn, report)
    conn.execute(insert(SectionVersion).values(section_id=section, version=1, content="v1"))
    conn.execute(insert(SectionSource).values(section_id=section, source_id=source))
    conn.execute(
        insert(Claim).values(section_id=section, section_version=1, sentence="x", source_id=source)
    )
    conn.execute(insert(Analysis).values(report_id=report, report_hash="h", result={}))
    conn.execute(
        insert(KbChunk).values(
            report_id=report, section_id=section, content="c", embedding=[0.0] * EMBEDDING_DIM
        )
    )
    session = conn.execute(
        insert(ChatSession)
        .values(report_id=report, user_id=user, thread_id=uuid.uuid4().hex)
        .returning(ChatSession.id)
    ).scalar_one()
    conn.execute(insert(ChatMessage).values(session_id=session, role=ChatRole.user, content="q"))
    conn.execute(insert(RunEvent).values(report_id=report, type="started"))
    add_section(conn, other_report)

    conn.execute(delete(Report).where(Report.id == report))

    for model in (Section, Source, Analysis, KbChunk, ChatSession, RunEvent):
        assert _count(conn, model.__table__, report_id=report) == 0, model.__tablename__
    for model in (SectionVersion, SectionSource, Claim):
        assert _count(conn, model.__table__, section_id=section) == 0, model.__tablename__
    assert _count(conn, ChatMessage.__table__, session_id=session) == 0
    # Another report of the same user is untouched.
    assert _count(conn, Section.__table__, report_id=other_report) == 1


def test_deleting_a_user_removes_their_reports_and_usage(conn: Connection) -> None:
    user, other_user = add_user(conn), add_user(conn)
    add_report(conn, user)
    add_report(conn, other_user)
    conn.execute(insert(Usage).values(user_id=user, day=func.current_date(), reports=1))

    conn.execute(delete(User).where(User.id == user))

    assert _count(conn, Report.__table__, user_id=user) == 0
    assert _count(conn, Usage.__table__, user_id=user) == 0
    assert _count(conn, Report.__table__, user_id=other_user) == 1


def test_usage_counters_cannot_go_negative(conn: Connection) -> None:
    user = add_user(conn)
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(insert(Usage).values(user_id=user, day=func.current_date(), reports=-1))
    report = add_report(conn, user)
    with pytest.raises(IntegrityError), conn.begin_nested():
        conn.execute(update(Report).where(Report.id == report).values(feedback_rounds=-1))


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("postgresql+psycopg://u:p@localhost:55433/researchpilot_test", True),
        ("postgresql+psycopg://u:p@localhost:5432/test_researchpilot", True),
        ("postgresql+psycopg://u:p@localhost:5432/researchpilot", False),
        ("postgresql+psycopg://u:p@localhost:5432/postgres", False),
    ],
)
def test_db_tests_refuse_non_test_databases(url: str, allowed: bool) -> None:
    if allowed:
        assert_is_test_database(url)
    else:
        with pytest.raises(RuntimeError, match="not a test database"):
            assert_is_test_database(url)
