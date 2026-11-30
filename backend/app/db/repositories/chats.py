"""Chat sessions and their message history (RP-42).

A chat session is one conversation about one report; its memory lives on its LangGraph
checkpoint thread (`thread_id`), and `chat_messages` keeps what the UI shows. Every entry point
takes `user_id` and only touches that user's chats (Contract 3).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import case, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, ChatRole, ChatSession, Report


async def create_chat(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> ChatSession:
    """A new chat about the user's report, on a fresh checkpoint thread. The caller checks that
    the report is theirs and commits."""
    stmt = (
        insert(ChatSession)
        .values(report_id=report_id, user_id=user_id, thread_id=uuid.uuid4().hex)
        .returning(ChatSession)
    )
    return (await session.execute(stmt)).scalar_one()


async def get_chat(
    session: AsyncSession, user_id: uuid.UUID, chat_id: uuid.UUID
) -> tuple[ChatSession, Report] | None:
    """The user's chat and its report, or None if the chat doesn't exist or isn't theirs."""
    stmt = (
        select(ChatSession, Report)
        .join(Report, Report.id == ChatSession.report_id)
        .where(
            ChatSession.id == chat_id,
            ChatSession.user_id == user_id,
            Report.user_id == user_id,
        )
    )
    row = (await session.execute(stmt)).one_or_none()
    return (row[0], row[1]) if row is not None else None


async def report_chats(
    session: AsyncSession, user_id: uuid.UUID, report_id: uuid.UUID
) -> list[ChatSession]:
    """The user's chat sessions about the report (to delete their checkpoint threads)."""
    stmt = select(ChatSession).where(
        ChatSession.report_id == report_id, ChatSession.user_id == user_id
    )
    return list((await session.scalars(stmt)).all())


async def list_messages(
    session: AsyncSession, user_id: uuid.UUID, chat_id: uuid.UUID
) -> list[ChatMessage]:
    """The user's chat's messages, oldest first (empty for another user's chat). Within one
    timestamp a question comes before an answer."""
    stmt = (
        select(ChatMessage)
        .join(ChatSession, ChatSession.id == ChatMessage.session_id)
        .where(ChatMessage.session_id == chat_id, ChatSession.user_id == user_id)
        .order_by(ChatMessage.created_at, case((ChatMessage.role == ChatRole.user, 0), else_=1))
    )
    return list((await session.scalars(stmt)).all())


async def add_turn(
    session: AsyncSession,
    chat_id: uuid.UUID,
    *,
    question: str,
    asked_at: datetime,
    answer: str,
    citations: list[dict[str, Any]],
    answered_at: datetime,
) -> uuid.UUID:
    """Store one question and its answer; returns the answer's id. The timestamps are the
    caller's (when it was asked, when it was answered), not the transaction's start, so the two
    rows keep their order. The caller has checked the chat is the user's and commits."""
    await session.execute(
        insert(ChatMessage).values(
            session_id=chat_id, role=ChatRole.user, content=question, created_at=asked_at
        )
    )
    stmt = (
        insert(ChatMessage)
        .values(
            session_id=chat_id,
            role=ChatRole.assistant,
            content=answer,
            citations=citations,
            created_at=answered_at,
        )
        .returning(ChatMessage.id)
    )
    return (await session.execute(stmt)).scalar_one()
