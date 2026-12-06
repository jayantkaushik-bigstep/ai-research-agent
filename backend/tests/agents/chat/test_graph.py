"""Chat graph (RP-41) with fake retrieval and fake LLMs, on an in-memory checkpointer using the
production serializer. Memory across a real Postgres restart is tests/db/test_chat_graph.py.

Cases: a follow-up ("what about its cost?") is condensed with the earlier turns, so retrieval
gets the question with its subject; the first question isn't condensed (no LLM call); a failed
condense falls back to the question; an off-topic question (no passage) answers not-found and
never calls the answer LLM; `[C#]` maps to source labels and citations (also in the formats the
real model writes: `【C1】`, `[ C1 ]`, `[C1, C2]`), invalid ones are stripped, duplicates merged,
an id in prose left alone and a passage citing no source never cited; `NOT_IN_REPORT` and an
answer left with no valid citation are both not-found; memory survives a new graph object on the
same checkpointer and is trimmed to MAX_STORED_MESSAGES; another user's report is not found;
every chat state type survives a checkpoint and unlisted ones don't.
"""

import enum
import inspect
import re
import uuid
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from app.agents.chat import graph as chat_graph
from app.agents.chat.graph import (
    CHAT_CHECKPOINT_TYPES,
    MAX_STORED_MESSAGES,
    NOT_FOUND,
    NOT_FOUND_TEXT,
    ChatAnswer,
    Citation,
    Passage,
    build_chat_graph,
    chat_checkpoint_serde,
    map_citations,
)
from app.kb.retriever import RetrievedChunk
from app.quota import ReportNotFound

SECTION = uuid.uuid4()


def chunk(content: str, labels: list[str], score: float = 0.9) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=uuid.uuid4(),
        section_id=SECTION,
        section_title="Costs",
        content=content,
        source_labels=labels,
        urls=[f"https://{label.lower()}.example.test/" for label in labels],
        score=score,
    )


class Fakes:
    def __init__(self) -> None:
        self.retrieved_for: list[str] = []  # standalone questions retrieval was asked
        self.condense_prompts: list[str] = []
        self.answer_prompts: list[str] = []
        self.chunks: list[RetrievedChunk] = [chunk("Scooters cost about 1 lakh [1].", ["S1"])]
        self.draft = "Electric scooters cost about one lakh rupees [C1]."
        self.condense_fails = False
        self.foreign = False


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    f = Fakes()

    async def retrieve(session, user_id, report_id, question, **kwargs) -> list[RetrievedChunk]:
        if f.foreign:
            raise ReportNotFound(report_id)
        f.retrieved_for.append(question)
        return f.chunks

    def get_llm(tier: str, schema: type | None = None) -> Any:
        def condense(prompt: Any) -> str:
            text = prompt.to_string()
            f.condense_prompts.append(text)
            if f.condense_fails:
                raise TimeoutError("provider down")
            # Like a real rewrite: name the subject from the conversation.
            question = re.search(r"<question>(.*)</question>", text).group(1)
            return f"{question.rstrip('?')} of electric scooters in India?"

        def answer(prompt: Any) -> str:
            f.answer_prompts.append(prompt.to_string())
            return f.draft

        return RunnableLambda(condense if tier == "fast" else answer)

    class NoSession:
        async def __aenter__(self) -> "NoSession":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(chat_graph, "retrieve_chunks", retrieve)
    monkeypatch.setattr(chat_graph, "get_llm", get_llm)
    monkeypatch.setattr(chat_graph, "get_sessionmaker", lambda: NoSession)
    return f


def saver() -> InMemorySaver:
    return InMemorySaver(serde=chat_checkpoint_serde())


def session(app=None):
    app = app or build_chat_graph(saver())
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    ids = {"user_id": str(uuid.uuid4()), "report_id": str(uuid.uuid4())}

    async def ask(question: str) -> ChatAnswer:
        return (await app.ainvoke({**ids, "question": question}, config))["answer"]

    return app, config, ask


# ---------------------------------------------------------------- condense


async def test_follow_up_is_condensed_with_its_subject(fakes: Fakes) -> None:
    _, _, ask = session()
    await ask("How fast is electric scooter adoption in India?")
    assert fakes.condense_prompts == []  # the first question stands on its own

    await ask("what about its cost?")

    (prompt,) = fakes.condense_prompts
    assert "User: How fast is electric scooter adoption in India?" in prompt
    assert "Assistant: Electric scooters cost about one lakh rupees [S1]." in prompt
    assert fakes.retrieved_for[-1] == "what about its cost of electric scooters in India?"


async def test_failed_condense_falls_back_to_the_question(fakes: Fakes) -> None:
    _, _, ask = session()
    await ask("How fast is adoption?")
    fakes.condense_fails = True
    result = await ask("and the cost?")
    assert fakes.retrieved_for[-1] == "and the cost?"
    assert not result.not_found


# ---------------------------------------------------------------- gate and answer


async def test_off_topic_question_is_not_found_without_an_answer_llm_call(fakes: Fakes) -> None:
    fakes.chunks = []  # the retriever's CHAT_MIN_SCORE gate found nothing close enough
    _, _, ask = session()
    result = await ask("Who won the 1983 cricket world cup?")
    assert result == NOT_FOUND and result.content == NOT_FOUND_TEXT
    assert fakes.answer_prompts == []


@pytest.mark.parametrize(
    ("message", "starts_with"),
    [
        ("Hi", "Hi!"),
        ("hello!!", "Hi!"),
        ("Hey there, how are you?", "Hi!"),
        ("Thank you so much!", "You're welcome"),
        ("bye", "Goodbye"),
        ("What can you do?", "I answer questions about this report"),
    ],
)
async def test_smalltalk_gets_a_fixed_reply_without_retrieval_or_llm(
    fakes: Fakes, message: str, starts_with: str
) -> None:
    _, _, ask = session()
    result = await ask(message)
    assert result.content.startswith(starts_with)
    assert not result.not_found and result.citations == []
    # No retrieval, no condense, no answer call: it can't claim anything about the report.
    assert fakes.retrieved_for == [] and fakes.condense_prompts == []
    assert fakes.answer_prompts == []


@pytest.mark.parametrize(
    "message",
    [
        "Hi, what does the report say about cost?",  # a real question after a greeting
        "write me a poem",  # an unrelated task is still "not in the report"
        "Who won the 1983 cricket world cup?",
    ],
)
async def test_only_bare_smalltalk_skips_the_report_path(fakes: Fakes, message: str) -> None:
    fakes.chunks = []
    _, _, ask = session()
    result = await ask(message)
    assert result == NOT_FOUND
    assert fakes.retrieved_for == [message]


@pytest.mark.parametrize(
    "draft",
    [
        "Costs fell [C1]. Range grew [C2]. Batteries got cheaper [C9].",
        # gpt-oss on Groq really writes fullwidth brackets
        "Costs fell 【C1】. Range grew 【C2】. Batteries got cheaper 【C9】.",
    ],
)
async def test_answer_cites_sources_and_strips_invalid_citations(fakes: Fakes, draft: str) -> None:
    fakes.chunks = [chunk("Costs fell [1][2].", ["S1", "S2"]), chunk("Range grew [3].", ["S3"])]
    fakes.draft = draft
    _, _, ask = session()
    result = await ask("What happened to costs?")

    assert result.content == "Costs fell [S1][S2]. Range grew [S3]. Batteries got cheaper."
    assert [(c.source_label, c.source_url) for c in result.citations] == [
        ("S1", "https://s1.example.test/"),
        ("S2", "https://s2.example.test/"),
        ("S3", "https://s3.example.test/"),
    ]
    assert all(
        c.section_id == str(SECTION) and c.section_title == "Costs" for c in result.citations
    )
    # Passages and the question reach the model as delimited, escaped data.
    (prompt,) = fakes.answer_prompts
    assert '<passage id="C1" section="Costs">Costs fell [1][2].</passage>' in prompt
    assert "<question>What happened to costs?</question>" in prompt


@pytest.mark.parametrize(
    "draft",
    [
        "NOT_IN_REPORT",
        "  NOT_IN_REPORT\n",
        "Sorry. NOT_IN_REPORT",
        "Scooters are popular.",
        "x [C7]",
        "x 【C7】",
    ],
)
async def test_declined_or_uncited_answers_are_not_found(fakes: Fakes, draft: str) -> None:
    fakes.draft = draft
    _, _, ask = session()
    assert await ask("Anything?") == NOT_FOUND


# ---------------------------------------------------------------- memory


async def test_memory_survives_a_new_graph_object(fakes: Fakes) -> None:
    shared = saver()
    _, config, ask = session(build_chat_graph(shared))
    await ask("How fast is electric scooter adoption?")

    restarted = build_chat_graph(shared)  # e.g. the next API process
    state = (await restarted.aget_state(config)).values
    assert [m.type for m in state["messages"]] == ["human", "ai"]


async def test_memory_is_trimmed(fakes: Fakes) -> None:
    app, config, ask = session()
    for i in range(MAX_STORED_MESSAGES):  # twice as many messages as are kept
        await ask(f"Question {i}?")
    messages = (await app.aget_state(config)).values["messages"]
    assert len(messages) == MAX_STORED_MESSAGES
    assert messages[0].content == f"Question {MAX_STORED_MESSAGES // 2}?"  # oldest dropped
    assert messages[-2].content == f"Question {MAX_STORED_MESSAGES - 1}?"


async def test_another_users_report_is_not_found(fakes: Fakes) -> None:
    fakes.foreign = True
    _, _, ask = session()
    with pytest.raises(ReportNotFound):
        await ask("What does it say?")


# ---------------------------------------------------------------- map_citations


def passage(pid: str, labels: list[str]) -> Passage:
    return Passage(
        id=pid,
        section_id="s",
        section_title="T",
        content="c",
        source_labels=labels,
        urls=[f"https://{label}.test/" for label in labels],
        score=0.9,
    )


@pytest.mark.parametrize(
    "draft",
    [
        "A [C1]. B [C1][C2] [C3]. C [C9][C3].",
        # Formats the real answer model (gpt-oss on Groq) writes besides `[C1]`:
        "A 【C1】. B 【C1】【C2】 【C3】. C 【C9】【C3】.",  # fullwidth brackets
        "A [ C1 ]. B [ C1 ][ C2 ] [ C3 ]. C [ C9 ][ C3 ].",  # spaces inside
        "A [C1]. B [C1, C2] [C3]. C [C9, C3].",  # several ids in one bracket
        "A 【C1】. B [ C1 ]【C2】 [C3]. C [C9,C3].",  # mixed
    ],
)
def test_adjacent_citations_merge_into_unique_labels(draft: str) -> None:
    passages = [passage("C1", ["S1"]), passage("C2", ["S1", "S3"]), passage("C3", ["S2"])]
    result = map_citations(draft, passages)
    assert result.content == "A [S1]. B [S1][S3][S2]. C [S2]."
    assert [c.source_label for c in result.citations] == ["S1", "S3", "S2"]


def test_ids_in_prose_are_not_citations() -> None:
    # Only a bracketed run is a citation: "C3PO" and a bare "C1" stay as written.
    result = map_citations("C3PO cites C1 [C1].", [passage("C1", ["S1"]), passage("C3", ["S2"])])
    assert result.content == "C3PO cites C1 [S1]."
    assert [c.source_label for c in result.citations] == ["S1"]


def test_passage_citing_no_source_is_never_a_citation() -> None:
    # e.g. a chunk of an insufficient-sources note: it has no S label to point at
    result = map_citations("A [C1]. B [C2].", [passage("C1", []), passage("C2", ["S4"])])
    assert result.content == "A. B [S4]."
    assert [c.source_label for c in result.citations] == ["S4"]


# ---------------------------------------------------------------- checkpoint types


def test_chat_types_survive_a_checkpoint_and_unlisted_ones_do_not() -> None:
    serde = chat_checkpoint_serde()
    value = {
        "passages": [passage("C1", ["S1"])],
        "answer": ChatAnswer(
            content="x",
            citations=[
                Citation(
                    section_id="s", section_title="T", source_label="S1", source_url="https://a/"
                )
            ],
        ),
    }
    assert serde.loads_typed(serde.dumps_typed(value)) == value

    class NotInState(BaseModel):
        secret: str

    restored = serde.loads_typed(serde.dumps_typed(NotInState(secret="s")))
    assert not isinstance(restored, NotInState)


def test_every_model_in_the_chat_graph_is_listed() -> None:
    used = {
        obj
        for _, obj in inspect.getmembers(chat_graph, inspect.isclass)
        if obj.__module__ == chat_graph.__name__
        and (issubclass(obj, BaseModel) or issubclass(obj, enum.Enum))
    }
    assert used <= set(CHAT_CHECKPOINT_TYPES)
