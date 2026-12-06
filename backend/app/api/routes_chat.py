"""Chat API (RP-42): chat sessions about one report, their history, and asking a question.

- `POST /api/reports/{id}/chats` starts a chat session (its own checkpoint thread, so memory is
  per session). The report must be in the knowledge base (`kb_ingested`), otherwise 409.
- `GET /api/chats/{cid}/messages` is the session's history, oldest first.
- `POST /api/chats/{cid}/messages` asks a question and answers over SSE (what
  `web/src/api/chat.ts` reads): `token` events with the answer's text, then exactly one
  `citations` event `{message_id, citations, not_found}`. If answering fails, a `failure` event
  `{error, request_id}` comes instead of `citations` (never `error`, as in the progress stream).

**Before the stream starts** (ordinary JSON `{error, request_id}` responses): an unknown chat or
another user's is a 404 (Contract 3); a question already being answered in this chat is a 409
(two runs on one checkpoint thread would lose a turn of memory); the `chat_msgs` daily quota or
the global LLM budget used up is a 429 with `reset_at`; Redis unavailable is a 503. The quota is
counted, and committed, before the graph runs, so a question that fails afterwards still counts.

**The tokens are the checked answer, not the model's raw output.** The chat graph (RP-41) runs
inline; the answer is streamed once `map_citations` has turned `[C#]` into the report's `[S#]`
labels and refused an uncited answer. The web keeps the streamed text as the answer, so streaming
the model's tokens live would show `[C#]` markers, `NOT_IN_REPORT`, or an answer the graph then
rejects as uncited (Contract 1). While the graph runs, FastAPI's SSE keep-alive pings hold the
connection open.

Both messages are stored (with the citations) before any token is sent. A not-found answer is an
assistant message without citations (the graph never keeps an answer that cites nothing), so
`not_found` isn't a separate column. If the client disconnects while the graph runs, nothing is
stored, the question still counts, and the LLM calls made so far are not added to the global
budget (the daily question quota still bounds them).
"""

import logging
import re
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.exceptions import LockError, RedisError

from app import quota
from app.agents.chat.graph import NOT_FOUND_TEXT, ChatAnswer
from app.db.models import ChatMessage as ChatMessageRow
from app.db.models import ChatRole, Report
from app.db.models import ChatSession as ChatSessionRow
from app.db.repositories import chats, reports
from app.deps import current_user_id
from app.logs import log_error_type, request_id_var
from app.observability import LlmCallCounter, run_config
from app.providers.embeddings import get_embedder
from app.quota import ReportNotFound
from app.schemas.chat import (
    AskBody,
    ChatCitation,
    ChatMessage,
    ChatSession,
    CitationsEvent,
    FailureEvent,
    TokenEvent,
)
from app.schemas.system import ErrorBody

logger = logging.getLogger(__name__)

router = APIRouter(tags=["chat"])

UserId = Annotated[uuid.UUID, Depends(current_user_id)]

# Longer than any answer can take (LLM timeouts and retries included); only a crashed API
# process leaves the lock to expire.
CHAT_LOCK_TIMEOUT_S = 300

NOT_INGESTED = "Prepare the report for questions first."
CHAT_BUSY = "This chat is still answering the previous question."
CHAT_UNAVAILABLE = "The chat is unavailable. Try again shortly."
ANSWER_FAILED = "Something went wrong while answering. Please ask again."
NOT_FOUND = "Not found"

_404 = {404: {"model": ErrorBody, "description": "Unknown report or chat (or another user's)"}}
_409_CREATE = {409: {"model": ErrorBody, "description": "The report isn't ingested yet"}}
_409_ASK = {409: {"model": ErrorBody, "description": "The chat is answering another question"}}
_503 = {503: {"model": ErrorBody, "description": "Redis is unavailable"}}
# 429 is documented app-wide (QuotaErrorBody).

# A word with the space after it, or leading space: the pieces join back to the exact text.
_PIECE = re.compile(r"\S+\s*|\s+")


def _pieces(text: str) -> list[str]:
    return _PIECE.findall(text)


def _message_out(row: ChatMessageRow) -> ChatMessage:
    citations = [ChatCitation.model_validate(c) for c in row.citations]
    return ChatMessage(
        id=row.id,
        role=row.role.value,
        content=row.content,
        citations=citations,
        # An uncited reply is "not found" only when it is that fixed text: a greeting's reply
        # has no citations either.
        not_found=(
            row.role == ChatRole.assistant and not citations and row.content == NOT_FOUND_TEXT
        ),
        created_at=row.created_at,
    )


async def _chat(
    request: Request, user_id: uuid.UUID, chat_id: uuid.UUID
) -> tuple[ChatSessionRow, Report]:
    async with request.app.state.sessionmaker() as session:
        found = await chats.get_chat(session, user_id, chat_id)
    if found is None:
        raise HTTPException(404, NOT_FOUND)
    return found


# ---------------------------------------------------------------- sessions and history


@router.post(
    "/api/reports/{report_id}/chats",
    status_code=201,
    response_model=ChatSession,
    responses={**_404, **_409_CREATE},
)
async def create_chat(report_id: uuid.UUID, request: Request, user_id: UserId) -> ChatSessionRow:
    """Start a chat about the report. The report must be prepared for questions (ingested)."""
    async with request.app.state.sessionmaker() as session, session.begin():
        report = await reports.get_report(session, user_id, report_id)
        if report is None:
            raise ReportNotFound(report_id)
        if not report.kb_ingested:
            raise HTTPException(409, NOT_INGESTED)
        return await chats.create_chat(session, user_id, report.id)


@router.get("/api/chats/{chat_id}/messages", response_model=list[ChatMessage], responses={**_404})
async def list_messages(chat_id: uuid.UUID, request: Request, user_id: UserId) -> list[ChatMessage]:
    """The chat's questions and answers, oldest first."""
    async with request.app.state.sessionmaker() as session:
        if await chats.get_chat(session, user_id, chat_id) is None:
            raise HTTPException(404, NOT_FOUND)
        rows = await chats.list_messages(session, user_id, chat_id)
    return [_message_out(row) for row in rows]


# ---------------------------------------------------------------- asking


@asynccontextmanager
async def answering(request: Request, chat_id: uuid.UUID) -> AsyncIterator[None]:
    """Hold the chat's "answering" lock (Redis) for the block: 409 if it's held already, 503 if
    Redis is unavailable. Asking holds it while the graph runs on the chat's checkpoint thread;
    deleting the report holds it until the delete commits, so no answer still running writes a
    checkpoint after the thread is deleted."""
    lock = request.app.state.redis.lock(
        f"chat:{chat_id}:answering",
        timeout=CHAT_LOCK_TIMEOUT_S,
        blocking=False,
        thread_local=False,  # one Lock object per request; asyncio tasks share a thread
    )
    try:
        acquired = await lock.acquire()
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("Chat lock unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, CHAT_UNAVAILABLE) from None
    if not acquired:
        raise HTTPException(409, CHAT_BUSY)
    try:
        yield
    finally:
        try:
            await lock.release()
        except (LockError, RedisError, OSError, TimeoutError) as exc:
            # Expired or Redis gone: it expires on its own (CHAT_LOCK_TIMEOUT_S).
            logger.warning("Chat lock not released chat_id=%s (%s)", chat_id, type(exc).__name__)


@dataclass(frozen=True)
class Turn:
    chat: ChatSessionRow
    report: Report
    question: str
    asked_at: datetime


async def start_turn(
    chat_id: uuid.UUID, body: AskBody, request: Request, user_id: UserId
) -> AsyncIterator[Turn]:
    """Everything checked before the stream starts, in order: the question is valid (422; the
    body is declared here, so FastAPI validates it before running this), the chat is the
    user's (404), no other question is being answered in it (409, held until the stream ends),
    the quotas (429). The quota use is committed here, before the graph runs."""
    chat, report = await _chat(request, user_id, chat_id)
    async with answering(request, chat.id):
        asked_at = datetime.now(UTC)  # after the lock: the previous answer is stored by now
        settings = request.app.state.settings
        async with request.app.state.sessionmaker() as session, session.begin():
            await quota.consume(session, user_id, "chat_msgs", settings=settings)
            await quota.check_llm_budget(session, settings=settings)
        yield Turn(chat=chat, report=report, question=body.content, asked_at=asked_at)


async def _answer(request: Request, turn: Turn, counter: LlmCallCounter) -> ChatAnswer:
    """Run the chat graph on the session's thread (its memory) and return the checked answer."""
    settings = request.app.state.settings
    report = turn.report
    config = run_config(
        report.id,
        report.user_id,
        report.pipeline_version.value,
        run_name="chat",
        settings=settings,
    )
    config["callbacks"] = [counter]
    config["configurable"] = {
        "thread_id": turn.chat.thread_id,
        "sessionmaker": request.app.state.sessionmaker,
        "embedder": get_embedder(settings),
        "settings": settings,
    }
    state: dict[str, Any] = await request.app.state.chat_graph.ainvoke(
        {"user_id": str(report.user_id), "report_id": str(report.id), "question": turn.question},
        config,
    )
    return state["answer"]


async def _record_calls(request: Request, user_id: uuid.UUID, calls: int) -> None:
    """Add a failed answer's LLM calls to the budget; best effort, in its own transaction."""
    try:
        async with request.app.state.sessionmaker() as session, session.begin():
            await quota.record_llm_calls(session, user_id, calls)
    except Exception as exc:  # noqa: BLE001 - the failure event matters more than the count
        logger.warning("LLM calls not recorded (%s)", type(exc).__name__)


@router.post(
    "/api/chats/{chat_id}/messages",
    response_class=EventSourceResponse,
    responses={**_404, **_409_ASK, **_503},
)
async def ask(
    turn: Annotated[Turn, Depends(start_turn)],
    request: Request,
    user_id: UserId,
) -> AsyncIterable[ServerSentEvent]:
    """Ask a question: `token` events with the answer, then one `citations` event (or a
    `failure` event). Counts against the daily chat message quota."""
    counter = LlmCallCounter()
    try:
        answer = await _answer(request, turn, counter)
        citations = [ChatCitation.model_validate(c.model_dump()) for c in answer.citations]
        async with request.app.state.sessionmaker() as session, session.begin():
            message_id = await chats.add_turn(
                session,
                turn.chat.id,
                question=turn.question,
                asked_at=turn.asked_at,
                answer=answer.content,
                citations=[c.model_dump() for c in citations],
                answered_at=datetime.now(UTC),
            )
            await quota.record_llm_calls(session, user_id, counter.calls)
    except Exception as exc:
        # The log gets the exception type and frames, the client fixed text (Contract 6).
        log_error_type(logger, f"Chat answer failed chat_id={turn.chat.id}", exc)
        await _record_calls(request, user_id, counter.calls)
        failure = FailureEvent(error=ANSWER_FAILED, request_id=request_id_var.get())
        yield ServerSentEvent(event="failure", data=failure.model_dump())
        return

    logger.info(
        "Chat answered chat_id=%s not_found=%s citations=%d llm_calls=%d",
        turn.chat.id,
        answer.not_found,
        len(citations),
        counter.calls,
    )
    for piece in _pieces(answer.content):
        yield ServerSentEvent(event="token", data=TokenEvent(text=piece).model_dump())
    final = CitationsEvent(message_id=message_id, citations=citations, not_found=answer.not_found)
    yield ServerSentEvent(event="citations", data=final.model_dump(mode="json"))
