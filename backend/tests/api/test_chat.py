"""Chat API (RP-42) against the throwaway test Postgres + Redis (`make test-deps`).

The app runs with its real lifespan (database, checkpointers, Redis), the real chat graph,
retriever and fake embedder over an ingested report; only the LLMs are fakes, which record
every prompt so a test can tell whether the answer model was called.

Covered:
- create a chat: 201 on an ingested report; not ingested → 409; unknown or another user's
  report → 404
- ask: `token` events whose text is the checked answer (`[C1]` mapped to `[S1]`), then one
  `citations` event with section + source label + URL and the stored message's id; both messages
  stored and returned by the history, oldest first
- an off-topic question (nothing above `CHAT_MIN_SCORE`, from the app's settings) → the
  not-found answer, with no answer LLM call; the history marks it `not_found`
- a follow-up is condensed with the chat's memory (the earlier question and answer)
- unknown or another user's chat → 404 on history and ask, with no quota counted
- the daily `chat_msgs` quota or the global LLM budget used up → 429 with `reset_at`, nothing
  stored or counted; a question while the chat is answering another → 409, no quota counted;
  Redis down → 503; an invalid question → 422, not counted
- LLM calls count towards the global budget, a failed answer's too
- the graph failing → a `failure` event, nothing stored, the question still counted, and the
  log carries the exception type but not its message (Contract 6)
"""

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import RunnableLambda
from redis.asyncio import Redis
from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.chat import graph as chat_graph
from app.agents.chat.graph import NOT_FOUND_TEXT
from app.db.models import ChatMessage, ChatSession, Report, Section, Source, Usage, User
from app.deps import LOCAL_USER_ID
from app.kb.ingest import ingest_report
from app.providers.embeddings import FakeEmbedder
from app.quota import next_reset
from tests.api.test_reports import Api, _api, _settings
from tests.db.factories import add_report, add_user

CHAT_MSGS_PER_DAY = 3
ANSWER = "It costs about one lakh rupees [C1]."
SOURCE_URL = "https://prices.example.test/scooters"


# ------------------------------------------------------------------------------------ fixtures


@dataclass
class FakeLlms:
    """The chat graph's LLMs: real fake chat models (so the LLM-call counter sees each call),
    behind steps that record their prompts. `answer_fails` makes the answer call fail after
    the model ran."""

    condense_prompts: list[str] = field(default_factory=list)
    answer_prompts: list[str] = field(default_factory=list)
    answer_fails: bool = False

    def get_llm(self, tier: str, schema: type | None = None) -> Any:
        if tier == "fast":
            prompts, reply = (
                self.condense_prompts,
                "How much does charging an electric scooter cost?",
            )
        else:
            prompts, reply = self.answer_prompts, ANSWER

        def record(prompt: Any) -> Any:
            prompts.append(prompt.to_string())
            return prompt

        def fail_if_asked(message: Any) -> Any:
            if tier == "strong" and self.answer_fails:
                raise RuntimeError("provider down: the question was 'How much does it cost?'")
            return message

        model = FakeListChatModel(responses=[reply])
        return RunnableLambda(record) | model | RunnableLambda(fail_if_asked)


@pytest.fixture
def llms(monkeypatch: pytest.MonkeyPatch) -> FakeLlms:
    fakes = FakeLlms()
    monkeypatch.setattr(chat_graph, "get_llm", fakes.get_llm)
    return fakes


@pytest.fixture
def cleanup(engine: Engine) -> Iterator[None]:
    """Removes the local user (and by cascade everything it owns) after the test."""
    yield
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == LOCAL_USER_ID))


@pytest.fixture
async def sessions(engine: Engine, database_url: str) -> AsyncIterator[async_sessionmaker]:
    async_engine = create_async_engine(database_url)
    yield async_sessionmaker(async_engine, expire_on_commit=False)
    await async_engine.dispose()


async def _report(sessions: async_sessionmaker, user_id: uuid.UUID, *, ingest: bool) -> dict:
    """A report of `user_id` with one cited section, ingested into its KB if asked."""
    async with sessions() as s, s.begin():
        if await s.get(User, user_id) is None:
            await s.execute(
                insert(User).values(
                    id=user_id, email=f"chat-{uuid.uuid4().hex[:8]}@example.test", password_hash="x"
                )
            )
        report_id = await s.scalar(
            insert(Report)
            .values(
                user_id=user_id,
                topic="Electric scooters in India",
                thread_id=uuid.uuid4().hex,
                pipeline_version="v2",
                status="done",
            )
            .returning(Report.id)
        )
        section_id = await s.scalar(
            insert(Section)
            .values(
                report_id=report_id,
                position=0,
                title="Costs",
                content="An electric scooter costs about one lakh rupees. [1]",
            )
            .returning(Section.id)
        )
        await s.execute(
            insert(Source).values(
                report_id=report_id,
                label="S1",
                url=SOURCE_URL,
                domain="prices.example.test",
                fetched_ok=True,
            )
        )
        if ingest:
            await ingest_report(s, report_id, embedder=FakeEmbedder())
    return {"report_id": report_id, "section_id": section_id}


@pytest.fixture
async def report(sessions: async_sessionmaker, cleanup: None) -> dict:
    """The local user's ingested report."""
    return await _report(sessions, LOCAL_USER_ID, ingest=True)


@pytest.fixture
async def api(
    engine: Engine, database_url: str, redis_url: str, cleanup: None, llms: FakeLlms
) -> AsyncIterator[Api]:
    settings = _settings(
        database_url,
        redis_url,
        chat_msgs_per_day=CHAT_MSGS_PER_DAY,
        embedding_provider="fake",
    )
    async with _api(settings) as a:
        yield a


@pytest.fixture
async def chat_id(api: Api, report: dict) -> str:
    response = await api.client.post(f"/api/reports/{report['report_id']}/chats")
    assert response.status_code == 201
    return response.json()["id"]


@pytest.fixture
def foreign_chat(engine: Engine) -> Iterator[dict[str, uuid.UUID]]:
    """Another user's ingested report and a chat about it: everything but ownership passes."""
    with engine.begin() as conn:
        other = add_user(conn)
        report_id = add_report(conn, other)
        conn.execute(update(Report).where(Report.id == report_id).values(kb_ingested=True))
        chat = conn.execute(
            insert(ChatSession)
            .values(report_id=report_id, user_id=other, thread_id=uuid.uuid4().hex)
            .returning(ChatSession.id)
        ).scalar_one()
    yield {"report_id": report_id, "chat_id": chat}
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == other))


# ------------------------------------------------------------------------------------ helpers


def sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    """(event, data) of each SSE message; comments (pings) are skipped."""
    events = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        event, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:") :].strip())
        if data:
            events.append((event, json.loads("\n".join(data))))
    return events


async def ask(client: httpx.AsyncClient, chat_id: Any, question: str) -> httpx.Response:
    return await client.post(f"/api/chats/{chat_id}/messages", json={"content": question})


async def chat_msgs_used(sessions: async_sessionmaker) -> int:
    async with sessions() as s:
        used = await s.scalar(select(Usage.chat_msgs).where(Usage.user_id == LOCAL_USER_ID))
    return used or 0


async def llm_calls_used(sessions: async_sessionmaker) -> int:
    async with sessions() as s:
        used = await s.scalar(select(Usage.llm_calls).where(Usage.user_id == LOCAL_USER_ID))
    return used or 0


async def stored_messages(sessions: async_sessionmaker, chat_id: Any) -> list[ChatMessage]:
    async with sessions() as s:
        rows = await s.scalars(
            select(ChatMessage)
            .where(ChatMessage.session_id == uuid.UUID(str(chat_id)))
            .order_by(ChatMessage.created_at)
        )
        return list(rows.all())


# ------------------------------------------------------------------------------------ sessions


async def test_create_chat_on_an_ingested_report(
    api: Api, report: dict, sessions: async_sessionmaker
) -> None:
    response = await api.client.post(f"/api/reports/{report['report_id']}/chats")

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "report_id", "created_at"}
    assert body["report_id"] == str(report["report_id"])
    async with sessions() as s:
        chat = await s.get(ChatSession, uuid.UUID(body["id"]))
    assert chat is not None and chat.user_id == LOCAL_USER_ID and chat.thread_id


async def test_create_chat_before_ingest_is_409(
    api: Api, sessions: async_sessionmaker, cleanup: None
) -> None:
    not_ingested = await _report(sessions, LOCAL_USER_ID, ingest=False)

    response = await api.client.post(f"/api/reports/{not_ingested['report_id']}/chats")

    assert response.status_code == 409
    assert set(response.json()) == {"error", "request_id"}
    async with sessions() as s:
        assert await s.scalar(select(ChatSession.id)) is None


async def test_create_chat_on_unknown_or_foreign_report_is_404(
    api: Api, foreign_chat: dict[str, uuid.UUID]
) -> None:
    for report_id in (uuid.uuid4(), foreign_chat["report_id"]):
        response = await api.client.post(f"/api/reports/{report_id}/chats")
        assert response.status_code == 404
        assert response.json()["error"] == "Not found"


# ------------------------------------------------------------------------------------ asking


async def test_answer_streams_tokens_then_citations_and_is_stored(
    api: Api, report: dict, chat_id: str, llms: FakeLlms, sessions: async_sessionmaker
) -> None:
    response = await ask(api.client, chat_id, "  How much does a scooter cost?  ")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = sse_events(response.text)
    *tokens, (last, final) = events
    assert len(tokens) > 1 and all(name == "token" for name, _ in tokens)
    text = "".join(data["text"] for _, data in tokens)
    assert text == "It costs about one lakh rupees [S1]."  # the checked answer, never `[C1]`
    assert last == "citations"
    assert final["not_found"] is False
    assert final["citations"] == [
        {
            "section_id": str(report["section_id"]),
            "section_title": "Costs",
            "source_label": "S1",
            "source_url": SOURCE_URL,
        }
    ]
    assert len(llms.answer_prompts) == 1

    question, answer = await stored_messages(sessions, chat_id)
    assert (question.role, question.content, question.citations) == (
        "user",
        "How much does a scooter cost?",
        [],
    )
    assert str(answer.id) == final["message_id"]
    assert (answer.content, answer.citations) == (text, final["citations"])
    assert await chat_msgs_used(sessions) == 1
    assert await llm_calls_used(sessions) == 1  # the answer (a first question isn't condensed)


async def test_history_returns_stored_messages_in_order(
    api: Api, chat_id: str, sessions: async_sessionmaker
) -> None:
    assert (await api.client.get(f"/api/chats/{chat_id}/messages")).json() == []
    await ask(api.client, chat_id, "How much does a scooter cost?")
    await ask(api.client, chat_id, "And to charge it?")

    response = await api.client.get(f"/api/chats/{chat_id}/messages")

    assert response.status_code == 200
    messages = response.json()
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "How much does a scooter cost?"),
        ("assistant", "It costs about one lakh rupees [S1]."),
        ("user", "And to charge it?"),
        ("assistant", "It costs about one lakh rupees [S1]."),
    ]
    assert [m["not_found"] for m in messages] == [False] * 4
    assert [len(m["citations"]) for m in messages] == [0, 1, 0, 1]
    assert set(messages[1]) == {"id", "role", "content", "citations", "not_found", "created_at"}


async def test_follow_up_is_condensed_with_the_chats_memory(
    api: Api, chat_id: str, llms: FakeLlms
) -> None:
    await ask(api.client, chat_id, "How much does a scooter cost?")
    assert llms.condense_prompts == []  # a first question needs no rewrite

    await ask(api.client, chat_id, "and to charge it?")

    (prompt,) = llms.condense_prompts
    assert "User: How much does a scooter cost?" in prompt
    assert "Assistant: It costs about one lakh rupees [S1]." in prompt
    assert "and to charge it?" in prompt
    # The answer model got the standalone question, not the bare follow-up.
    assert "How much does charging an electric scooter cost?" in llms.answer_prompts[-1]


async def test_off_topic_question_is_not_found_without_an_answer_llm_call(
    database_url: str,
    redis_url: str,
    report: dict,
    llms: FakeLlms,
    sessions: async_sessionmaker,
) -> None:
    # No passage of the report is close enough (the app's CHAT_MIN_SCORE, not the env's).
    settings = _settings(database_url, redis_url, embedding_provider="fake", chat_min_score=0.999)
    async with _api(settings) as api:
        chat = (await api.client.post(f"/api/reports/{report['report_id']}/chats")).json()["id"]
        response = await ask(api.client, chat, "Who won the 1998 football world cup?")
        history = (await api.client.get(f"/api/chats/{chat}/messages")).json()

    *tokens, (last, final) = sse_events(response.text)
    assert "".join(data["text"] for _, data in tokens) == NOT_FOUND_TEXT
    assert last == "citations"
    assert final["not_found"] is True and final["citations"] == []
    assert llms.answer_prompts == []  # the answer LLM is never called
    assert history[1]["content"] == NOT_FOUND_TEXT
    assert history[1]["not_found"] is True and history[1]["citations"] == []


# ------------------------------------------------------------------------------------ refusals


async def test_unknown_or_foreign_chat_is_404(
    api: Api, report: dict, foreign_chat: dict[str, uuid.UUID], sessions: async_sessionmaker
) -> None:
    for chat in (uuid.uuid4(), foreign_chat["chat_id"]):
        history = await api.client.get(f"/api/chats/{chat}/messages")
        asked = await ask(api.client, chat, "How much does a scooter cost?")
        assert (history.status_code, asked.status_code) == (404, 404)
        assert asked.json()["error"] == "Not found"
    assert await chat_msgs_used(sessions) == 0
    assert await stored_messages(sessions, foreign_chat["chat_id"]) == []


@pytest.mark.parametrize("limit", ["chat_msgs", "llm_budget"])
async def test_used_up_quota_is_429_with_reset_at(
    limit: str,
    database_url: str,
    redis_url: str,
    report: dict,
    llms: FakeLlms,
    sessions: async_sessionmaker,
) -> None:
    settings = _settings(
        database_url,
        redis_url,
        embedding_provider="fake",
        chat_msgs_per_day=CHAT_MSGS_PER_DAY,
        llm_calls_per_day=2 if limit == "llm_budget" else None,
    )
    async with _api(settings) as api:
        chat = (await api.client.post(f"/api/reports/{report['report_id']}/chats")).json()["id"]
        # Today's use so far: the daily question cap, or the global LLM budget (2 calls: the
        # first answer, then a condense and an answer).
        for _ in range(CHAT_MSGS_PER_DAY if limit == "chat_msgs" else 2):
            response = await ask(api.client, chat, "How much does a scooter cost?")
            assert response.status_code == 200
        asked, prompts = await chat_msgs_used(sessions), len(llms.answer_prompts)

        response = await ask(api.client, chat, "One more?")

    assert response.status_code == 429
    body = response.json()
    assert body["reset_at"] == next_reset().isoformat().replace("+00:00", "Z")
    assert "Retry-After" in response.headers
    assert len(llms.answer_prompts) == prompts  # no answer LLM call
    assert await chat_msgs_used(sessions) == asked  # a refused question isn't counted
    assert len(await stored_messages(sessions, chat)) == 2 * asked


async def test_question_while_the_chat_is_answering_is_409(
    api: Api, chat_id: str, redis_url: str, llms: FakeLlms, sessions: async_sessionmaker
) -> None:
    redis = Redis.from_url(redis_url)
    key = f"chat:{chat_id}:answering"
    await redis.set(key, "another-request", ex=60)
    try:
        response = await ask(api.client, chat_id, "How much does a scooter cost?")
        assert await redis.get(key) == b"another-request"  # someone else's lock is kept
    finally:
        await redis.delete(key)
        await redis.aclose()

    assert response.status_code == 409
    assert llms.answer_prompts == []
    assert await chat_msgs_used(sessions) == 0

    # Once that answer is done, the lock is free again (and released after this one).
    assert (await ask(api.client, chat_id, "How much does a scooter cost?")).status_code == 200
    assert (await ask(api.client, chat_id, "And to charge it?")).status_code == 200


async def test_redis_down_is_503(api: Api, chat_id: str, sessions: async_sessionmaker) -> None:
    working = api.app.state.redis
    api.app.state.redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    try:
        response = await ask(api.client, chat_id, "How much does a scooter cost?")
    finally:
        await api.app.state.redis.aclose()
        api.app.state.redis = working

    assert response.status_code == 503
    assert set(response.json()) == {"error", "request_id"}
    assert await chat_msgs_used(sessions) == 0


async def test_failed_answer_is_a_failure_event_and_stores_nothing(
    api: Api,
    chat_id: str,
    llms: FakeLlms,
    sessions: async_sessionmaker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    llms.answer_fails = True

    response = await ask(api.client, chat_id, "How much does a scooter cost?")

    assert response.status_code == 200
    ((event, data),) = sse_events(response.text)
    assert event == "failure"
    assert data["error"] == "Something went wrong while answering. Please ask again."
    assert data["request_id"] == response.headers["X-Request-ID"]
    assert "provider down" not in response.text  # no exception details reach the client
    assert await stored_messages(sessions, chat_id) == []
    assert await chat_msgs_used(sessions) == 1  # counted before the graph ran
    assert await llm_calls_used(sessions) == 1  # the failed answer's call still counts
    # The log has the exception type, never its message (it quotes the question).
    assert "Chat answer failed" in caplog.text and "RuntimeError" in caplog.text
    assert "the question was" not in caplog.text


@pytest.mark.parametrize("content", ["", "   ", "x" * 2001])
async def test_invalid_question_is_422_and_not_counted(
    api: Api, chat_id: str, content: str, llms: FakeLlms, sessions: async_sessionmaker
) -> None:
    response = await ask(api.client, chat_id, content)
    assert response.status_code == 422
    assert await chat_msgs_used(sessions) == 0
    assert llms.answer_prompts == []


async def test_greeting_reply_is_not_marked_not_found_in_history(
    api: Api, chat_id: str, llms: FakeLlms
) -> None:
    response = await ask(api.client, chat_id, "Hi")
    history = (await api.client.get(f"/api/chats/{chat_id}/messages")).json()

    *_, (last, final) = sse_events(response.text)
    assert last == "citations" and final["not_found"] is False and final["citations"] == []
    assert llms.answer_prompts == []  # a greeting never reaches the answer model
    assert history[1]["not_found"] is False and history[1]["citations"] == []
