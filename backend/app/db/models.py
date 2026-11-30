"""Database tables (RP-4). Mirrors the "Data Layer" section of the plan.

LangGraph checkpoint tables are not defined here: `AsyncPostgresSaver.setup()` owns them and
Alembic ignores them (see `migrations/env.py`).
"""

import enum
import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# One-way door: changing the embedding model's dimension needs a migration and a full
# re-embed of every ingested report (plan, "Rollback Path").
EMBEDDING_DIM = 384


class ReportStatus(enum.StrEnum):
    queued = "queued"
    planning = "planning"
    awaiting_outline = "awaiting_outline"
    researching = "researching"
    awaiting_feedback = "awaiting_feedback"
    revising = "revising"
    done = "done"
    failed = "failed"


class SectionStatus(enum.StrEnum):
    pending = "pending"
    drafting = "drafting"
    ready = "ready"
    weak = "weak"
    insufficient_sources = "insufficient_sources"


class ClaimVerdict(enum.StrEnum):
    supported = "supported"
    partial = "partial"
    unsupported = "unsupported"
    unverified = "unverified"


class PipelineVersion(enum.StrEnum):
    v1 = "v1"
    v2 = "v2"


class ChatRole(enum.StrEnum):
    user = "user"
    assistant = "assistant"


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    """Stored as VARCHAR + CHECK (not a native PG enum), so adding a value is a simple migration."""
    return Enum(
        cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [m.value for m in members],
    )


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _fk(target: str, *, index: bool = False) -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), ForeignKey(target, ondelete="CASCADE"), nullable=False, index=index
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class Report(Base):
    __tablename__ = "reports"
    __table_args__ = (
        Index("ix_reports_user_id_created_at", "user_id", text("created_at DESC")),
        CheckConstraint("feedback_rounds >= 0", name="feedback_rounds_non_negative"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = _fk("users.id")
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[ReportStatus] = mapped_column(
        _enum(ReportStatus, "report_status"),
        server_default=ReportStatus.queued.value,
        nullable=False,
    )
    thread_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    pipeline_version: Mapped[PipelineVersion] = mapped_column(
        _enum(PipelineVersion, "pipeline_version"), nullable=False
    )
    kb_ingested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), nullable=False)
    # Feedback rounds used on this report, capped by FEEDBACK_PER_REPORT (RP-18).
    feedback_rounds: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Section(Base):
    __tablename__ = "sections"
    __table_args__ = (
        # Deferred so sections can be reordered (positions swapped) in one transaction.
        UniqueConstraint("report_id", "position", deferrable=True, initially="DEFERRED"),
        CheckConstraint("position >= 0", name="position_non_negative"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = _fk("reports.id")
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    subtopics: Mapped[list[str]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), nullable=False
    )
    content: Mapped[str] = mapped_column(Text, server_default="", nullable=False)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"), nullable=False)
    status: Mapped[SectionStatus] = mapped_column(
        _enum(SectionStatus, "section_status"),
        server_default=SectionStatus.pending.value,
        nullable=False,
    )


class SectionVersion(Base):
    __tablename__ = "section_versions"

    section_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sections.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    change_request: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (
        UniqueConstraint("report_id", "label"),
        UniqueConstraint("report_id", "url"),
        # Contract 1 (no citation, no claim): only a successfully fetched page gets a label.
        CheckConstraint("label IS NULL OR fetched_ok", name="label_requires_fetched_ok"),
        CheckConstraint("label ~ '^S[1-9][0-9]*$'", name="label_format"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = _fk("reports.id")
    label: Mapped[str | None] = mapped_column(String(16))
    url: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    fetched_ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer)
    fetched_at: Mapped[datetime] = _created_at()


class SectionSource(Base):
    __tablename__ = "section_sources"

    section_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sections.id", ondelete="CASCADE"), primary_key=True
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sources.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )


class Claim(Base):
    __tablename__ = "claims"

    id: Mapped[uuid.UUID] = _uuid_pk()
    section_id: Mapped[uuid.UUID] = _fk("sections.id", index=True)
    section_version: Mapped[int] = mapped_column(Integer, nullable=False)
    sentence: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[uuid.UUID] = _fk("sources.id", index=True)
    verdict: Mapped[ClaimVerdict] = mapped_column(
        _enum(ClaimVerdict, "claim_verdict"),
        server_default=ClaimVerdict.unverified.value,
        nullable=False,
    )
    note: Mapped[str | None] = mapped_column(Text)


class Analysis(Base):
    __tablename__ = "analyses"

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = _fk("reports.id", index=True)
    report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class KbChunk(Base):
    __tablename__ = "kb_chunks"
    __table_args__ = (
        Index(
            "ix_kb_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = _fk("reports.id", index=True)
    section_id: Mapped[uuid.UUID] = _fk("sections.id", index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIM), nullable=False)
    # "metadata" is reserved on declarative classes, so the attribute is `meta`.
    meta: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = _fk("reports.id", index=True)
    user_id: Mapped[uuid.UUID] = _fk("users.id", index=True)
    thread_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_messages_session_id_created_at", "session_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = _fk("chat_sessions.id")
    role: Mapped[ChatRole] = mapped_column(_enum(ChatRole, "chat_role"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = _created_at()


class RunEvent(Base):
    __tablename__ = "run_events"
    __table_args__ = (Index("ix_run_events_report_id_id", "report_id", "id"),)

    # bigserial-style id: SSE replay uses it as Last-Event-ID, so it must only grow.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    report_id: Mapped[uuid.UUID] = _fk("reports.id")
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = _created_at()


class Usage(Base):
    __tablename__ = "usage"
    __table_args__ = (
        CheckConstraint(
            "reports >= 0 AND chat_msgs >= 0 AND feedback >= 0 AND llm_calls >= 0",
            name="counters_non_negative",
        ),
        CheckConstraint("analyses >= 0", name="analyses_non_negative"),
        # The global LLM budget sums one day across all users (RP-18).
        Index("ix_usage_day", "day"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    reports: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    chat_msgs: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    feedback: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    llm_calls: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)
    analyses: Mapped[int] = mapped_column(Integer, server_default=text("0"), nullable=False)


class FetchCache(Base):
    """Shared across users; holds public pages only (no user data)."""

    __tablename__ = "fetch_cache"

    url_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    extracted_text: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer)
    fetched_at: Mapped[datetime] = _created_at()
