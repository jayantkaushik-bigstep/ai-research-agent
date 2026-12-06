"""Chat graph (RP-41): answer questions about one report, only from that report.

```
START → smalltalk (a greeting, thanks, bye) ──────────────────────────────┐
      → condense → retrieve → no passages: not_found ─────────────────────┤
                            → answer → map_citations ──────────────────────┴→ remember → END
```

One run answers one question. The chat API (RP-42) runs it inline on the chat session's
`thread_id` with input `{"user_id", "report_id", "question"}`; the result is `state["answer"]`,
a `ChatAnswer` (`content`, `citations`, `not_found`) matching the web contract
(web/src/api/chat.ts). The API streams that checked answer once the run ends, never the answer
model's raw tokens: those carry `[C#]` markers, may be `NOT_IN_REPORT`, or may form an answer
`map_citations` refuses (Contract 1).

- **smalltalk:** a bare greeting, thanks, goodbye or "what can you do?" (`smalltalk_reply`, a
  deterministic pattern match: no LLM, no retrieval) gets a fixed friendly reply that says
  nothing about the report, so Contract 1 is untouched. Anything else, including an unrelated
  task ("write me a poem"), takes the report path below and ends "This isn't covered in the
  report." when the report doesn't answer it.
- **condense:** with earlier turns, the fast LLM rewrites the question into a standalone one
  using the last `HISTORY_MESSAGES` messages ("what about its cost?" → "... cost of electric
  scooters?"). The first question is used as is, with no LLM call. If the rewrite fails, the
  original question is used: retrieval still works, just less precisely.
- **retrieve:** `app.kb.retriever.retrieve`, top-5 of this report only, ownership-checked
  (another user's report raises `ReportNotFound`). The `CHAT_MIN_SCORE` gate lives there: when
  nothing is close enough it returns no chunks.
- **not_found** (no passages): "This isn't covered in the report." **The answer LLM is never
  called**, so an off-topic question costs no answer tokens and can't be answered from the
  model's own knowledge.
- **answer:** the strong LLM answers from the passages only, citing them as `[C#]`, or replies
  `NOT_IN_REPORT`. Passages and the question are delimited untrusted data.
- **map_citations:** each valid `[C#]` becomes the source labels of that passage (`[S3]`) and a
  citation (section + label + URL); unknown ids, and passages that cite no source, are stripped.
  Markers are parsed in every form the real model writes, not just the prompted `[C1]`:
  fullwidth `【C1】`, spaces inside (`[ C1 ]`) and several ids in one bracket (`[C1, C2]`).
  An answer that is `NOT_IN_REPORT`, or that keeps no valid citation, becomes the not-found
  answer: an uncited claim is never shown (CLAUDE.md Contract 1).
- **remember / memory:** the question and the shown answer are appended to `messages` on the
  session's checkpointer thread, which is trimmed to the last `MAX_STORED_MESSAGES`, so memory
  survives a restart and never grows without bound. Use `chat_checkpoint_serde()` for its saver.

Logs carry ids, counts and outcomes only, never the question, passages or answer (Contract 6).
"""

import html
import logging
import re
import uuid
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, RemoveMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat.prompts import ANSWER_PROMPT, CONDENSE_PROMPT, NOT_IN_REPORT
from app.db.session import get_sessionmaker
from app.kb.retriever import retrieve as retrieve_chunks
from app.providers.llm import get_llm

logger = logging.getLogger(__name__)

HISTORY_MESSAGES = 6  # the last 6 turns (messages) condense a follow-up question
MAX_STORED_MESSAGES = 20  # memory kept per chat session
NOT_FOUND_TEXT = "This isn't covered in the report."

# Smalltalk: a message that is only a greeting, thanks, goodbye or "what can you do?" gets a fixed
# reply. Matching is on the whole (normalised) message, so "hi, what does the report say about
# cost?" is a real question and still goes through retrieval.
_GREET = (
    r"(?:hi+|hello+|hey+|heya|hola|namaste|yo|sup|howdy|greetings"
    r"|good (?:morning|afternoon|evening|day))"
)
_ADDRESS = r"(?: (?:there|team|bot|assistant|everyone|all|friend))?"
_HOW_ARE_YOU = (
    r"(?:how are you(?: doing)?(?: today)?|how is it going|how s it going|what s up|whats up)"
)
_SMALLTALK: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(rf"{_GREET}{_ADDRESS}(?: {_HOW_ARE_YOU})?|{_HOW_ARE_YOU}"),
        "Hi! Ask me anything about this report and I'll answer from it.",
    ),
    (
        re.compile(
            r"(?:great |ok |okay )?(?:thanks?|thank you|thx|ty|cheers)(?: (?:so|very) much)?"
            r"|ok(?:ay)?|got it|cool|nice|great|awesome|perfect"
        ),
        "You're welcome! Ask another question about the report anytime.",
    ),
    (
        re.compile(r"bye+|goodbye|good night|see you(?: later)?|cya|take care"),
        "Goodbye! Come back whenever you have more questions about the report.",
    ),
    (
        re.compile(
            r"help|what can you do|who are you|what are you"
            r"|how (?:do|can) i use (?:you|this)|how does this work"
        ),
        "I answer questions about this report, using only what it says, with the sources it "
        "cites. Try asking about a section or a figure in it.",
    ),
]

# A run of adjacent citation markers (and the space before it), and the numbers inside one run.
# The prompt asks for `[C1]`, but the real answer model also writes `【C1】` (fullwidth brackets),
# `[ C1 ]` and `[C1, C2]`; all of them are accepted. `_CITATION_ID` only ever runs on a matched
# run, so a `C3` in the prose itself is never read as a citation.
_CITATION_RUN = re.compile(r"(?:\s*[\[【]\s*C\d+(?:\s*,\s*C\d+)*\s*[\]】])+")
_CITATION_ID = re.compile(r"C(\d+)")


class Passage(BaseModel):
    """A retrieved report chunk, as the answer node sees it. `id` is its `C#` marker."""

    id: str
    section_id: str
    section_title: str
    content: str
    source_labels: list[str] = Field(default_factory=list)
    urls: list[str] = Field(default_factory=list)
    score: float


class Citation(BaseModel):
    section_id: str
    section_title: str
    source_label: str
    source_url: str


class ChatAnswer(BaseModel):
    content: str
    citations: list[Citation] = Field(default_factory=list)
    not_found: bool = False


NOT_FOUND = ChatAnswer(content=NOT_FOUND_TEXT, not_found=True)

# Every non-builtin type in the chat state (messages are on LangGraph's built-in safe list).
CHAT_CHECKPOINT_TYPES: tuple[type, ...] = (Passage, Citation, ChatAnswer)


class ChatState(TypedDict, total=False):
    user_id: str
    report_id: str
    question: str
    messages: Annotated[list[AnyMessage], add_messages]
    standalone: str
    passages: list[Passage]
    draft: str
    answer: ChatAnswer


# ---------------------------------------------------------------- pure helpers


def _escape(text: str) -> str:
    return html.escape(text, quote=True)


def history_block(messages: list[AnyMessage]) -> str:
    lines = []
    for message in messages[-HISTORY_MESSAGES:]:
        role = "User" if message.type == "human" else "Assistant"
        lines.append(f"{role}: {_escape(str(message.content))}")
    return "\n".join(lines)


def passages_block(passages: list[Passage]) -> str:
    return "\n".join(
        f'<passage id="{p.id}" section="{_escape(p.section_title)}">{_escape(p.content)}</passage>'
        for p in passages
    )


def map_citations(draft: str, passages: list[Passage]) -> ChatAnswer:
    """`[C#]` → source labels and citations; invalid ones stripped; uncited → not found."""
    text = draft.strip()
    if not text or NOT_IN_REPORT in text:
        return NOT_FOUND
    by_id = {p.id: p for p in passages}
    citations: dict[tuple[str, str], Citation] = {}

    def replace(group: re.Match[str]) -> str:
        """One run of adjacent markers (`[C1][C3]`, `【C1】`, `[C1, C3]`) → its unique source
        labels (`[S1][S4]`)."""
        labels: list[str] = []
        for number in _CITATION_ID.findall(group.group(0)):
            passage = by_id.get(f"C{number}")
            if passage is None:
                continue  # an id the model wasn't given
            # Only labels with a URL become markers, so every marker has a citation to show.
            for label, url in zip(passage.source_labels, passage.urls, strict=False):
                citations.setdefault(
                    (passage.section_id, label),
                    Citation(
                        section_id=passage.section_id,
                        section_title=passage.section_title,
                        source_label=label,
                        source_url=url,
                    ),
                )
                if label not in labels:
                    labels.append(label)
        return " " + "".join(f"[{label}]" for label in labels) if labels else ""

    content = _CITATION_RUN.sub(replace, text).strip()
    if not citations:
        return NOT_FOUND  # no valid citation left: never show an uncited answer
    return ChatAnswer(content=content, citations=list(citations.values()))


def smalltalk_reply(question: str) -> str | None:
    """The fixed reply when the whole message is a greeting, thanks or goodbye, else None."""
    text = re.sub(r"[^a-z0-9 ]+", " ", question.lower().replace("'", " ")).strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return None
    for pattern, reply in _SMALLTALK:
        if pattern.fullmatch(text):
            return reply
    return None


# ---------------------------------------------------------------- nodes


async def condense(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
    question = state["question"].strip()
    history = state.get("messages", [])
    standalone = question
    if history:
        chain = CONDENSE_PROMPT | get_llm("fast") | StrOutputParser()
        try:
            rewritten = await chain.ainvoke(
                {"history": history_block(history), "question": _escape(question)}, config
            )
            standalone = rewritten.strip() or question
        except Exception as exc:  # noqa: BLE001 - a failed rewrite falls back to the question
            logger.warning(
                "chat condense failed (%s), using the question as is, report_id=%s",
                type(exc).__name__,
                state.get("report_id"),
            )
    return {"standalone": standalone, "passages": [], "draft": ""}


async def retrieve(state: ChatState, config: RunnableConfig) -> dict[str, list[Passage]]:
    configurable = config.get("configurable", {})
    sessionmaker: async_sessionmaker[AsyncSession] = (
        configurable.get("sessionmaker") or get_sessionmaker()
    )
    async with sessionmaker() as session:
        chunks = await retrieve_chunks(
            session,
            uuid.UUID(state["user_id"]),
            uuid.UUID(state["report_id"]),
            state["standalone"],
            embedder=configurable.get("embedder"),
            settings=configurable.get("settings"),  # the caller's CHAT_MIN_SCORE (the API's)
        )
    passages = [
        Passage(
            id=f"C{i}",
            section_id=str(chunk.section_id),
            section_title=chunk.section_title,
            content=chunk.content,
            source_labels=chunk.source_labels,
            urls=chunk.urls,
            score=chunk.score,
        )
        for i, chunk in enumerate(chunks, start=1)
    ]
    return {"passages": passages}


def _entry(state: ChatState) -> str:
    return "smalltalk" if smalltalk_reply(state["question"]) else "condense"


def smalltalk(state: ChatState) -> dict[str, ChatAnswer]:
    """A fixed reply with no claim about the report, so it carries no citation by design."""
    return {"answer": ChatAnswer(content=smalltalk_reply(state["question"]) or NOT_FOUND_TEXT)}


def _has_passages(state: ChatState) -> str:
    return "answer" if state.get("passages") else "not_found"


def not_found(state: ChatState) -> dict[str, ChatAnswer]:
    return {"answer": NOT_FOUND}


async def answer(state: ChatState, config: RunnableConfig) -> dict[str, str]:
    chain = ANSWER_PROMPT | get_llm("strong") | StrOutputParser()
    draft = await chain.ainvoke(
        {
            "passages": passages_block(state["passages"]),
            "question": _escape(state["standalone"]),
        },
        config,  # passes the caller's callbacks on (tracing, LLM-call counting)
    )
    return {"draft": draft}


def cite(state: ChatState) -> dict[str, ChatAnswer]:
    return {"answer": map_citations(state.get("draft", ""), state.get("passages", []))}


def remember(state: ChatState) -> dict[str, list[AnyMessage]]:
    """Append this turn to memory and drop the oldest messages beyond MAX_STORED_MESSAGES."""
    result = state["answer"]
    stored = state.get("messages", [])
    excess = len(stored) + 2 - MAX_STORED_MESSAGES
    removals = [RemoveMessage(id=m.id) for m in stored[: max(0, excess)]]
    logger.info(
        "chat answered report_id=%s not_found=%s citations=%d passages=%d",
        state.get("report_id"),
        result.not_found,
        len(result.citations),
        len(state.get("passages", [])),
    )
    return {
        "messages": [
            *removals,
            HumanMessage(content=state["question"].strip()),
            AIMessage(content=result.content),
        ]
    }


def build_chat_graph(checkpointer: Checkpointer = None) -> CompiledStateGraph:
    """The chat graph. Memory needs a checkpointer using `chat_checkpoint_serde()`."""
    graph = StateGraph(ChatState)
    graph.add_node("condense", condense)
    graph.add_node("retrieve", retrieve)
    graph.add_node("not_found", not_found)
    graph.add_node("smalltalk", smalltalk)
    graph.add_node("answer", answer)
    graph.add_node("map_citations", cite)
    graph.add_node("remember", remember)
    graph.add_conditional_edges(START, _entry, ["smalltalk", "condense"])
    graph.add_edge("condense", "retrieve")
    graph.add_conditional_edges("retrieve", _has_passages, ["answer", "not_found"])
    graph.add_edge("answer", "map_citations")
    graph.add_edge("map_citations", "remember")
    graph.add_edge("not_found", "remember")
    graph.add_edge("smalltalk", "remember")
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)


def chat_checkpoint_serde() -> JsonPlusSerializer:
    """LangGraph's serializer loading back only the chat state's types (as `checkpoint_serde`
    does for the research graph): no "will be blocked" warning, no unexpected type imported."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHAT_CHECKPOINT_TYPES)
