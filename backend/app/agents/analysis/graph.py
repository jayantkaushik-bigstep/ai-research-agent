"""Analysis graph (RP-36): sentiment and recommendations for a finished report.

A separate LangGraph graph (ADR 0002), run by the T37 `run_analysis` job:

    START → load_report → [section_sentiment × N (Send)] + [source_sentiment × batches (Send)]
          → overall_sentiment → recommendations → validate_refs → persist → END

Input: `{"report_id": str, "user_id": str}`. Output: `{"analysis_id", "report_hash", "result"}`,
where `result` is the `AnalysisResult` also stored in `analyses.result` next to `report_hash`.

- `load_report` reads the report (ownership-checked, `store.py`) and computes `report_hash`
  from the same snapshot the LLM sees, so an edit made while the analysis runs shows as stale.
  A report with no completed section raises `NothingToAnalyse` (T37 refuses with 409 first).
- Sentiment: fast tier per section (one `Send` each) and per cited source (`Send` per batch of
  `SOURCE_BATCH` sources, judged from up to `SOURCE_CLAIMS` report sentences citing it, since
  page text isn't stored); strong tier for the overall
  sentiment (with a justification) and the recommendations, which need the whole report.
- `validate_refs` drops a recommendation item unless every section id is an analysed section
  and every source label is cited (via `section_sources`) by one of the item's sections, and it
  has at least one of each. Source sentiments keep only labels of their own batch.

Degradation: a call whose answer doesn't parse (including a label outside positive / neutral /
negative) is retried once; a provider error (after `get_llm`'s retries and fallback) or a second
bad answer leaves that part out and lists it in `result.missing` with our own reason. Nothing is
invented to fill the gap; the analysis is still stored.

Logs carry ids, counts and exception types only, never report or source text (Contract 6).
"""

import html
import logging
import operator
import uuid
from typing import Annotated, Any, TypedDict

from langchain_core.prompts import ChatPromptTemplate
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Send
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.analysis import store
from app.agents.analysis.prompts import (
    OVERALL_SENTIMENT_PROMPT,
    RECOMMENDATIONS_PROMPT,
    SECTION_SENTIMENT_PROMPT,
    SOURCE_SENTIMENT_PROMPT,
)
from app.agents.analysis.schemas import (
    AnalysisResult,
    Missing,
    OverallAnswer,
    OverallSentiment,
    RecommendationItem,
    RecommendationsAnswer,
    ReportSnapshot,
    SectionSentiment,
    SectionSnapshot,
    SentimentAnswer,
    SourceSentiment,
    SourceSentimentAnswers,
    SourceSnapshot,
)
from app.db.session import get_sessionmaker
from app.providers.llm import Tier, get_llm

logger = logging.getLogger(__name__)

ATTEMPTS = 2  # one retry of a malformed answer
SOURCE_BATCH = 5
SOURCE_CLAIMS = 10  # report sentences shown to the model per source
MAX_ITEMS = 5  # per recommendation category, after validation
CATEGORIES = ("takeaways", "opportunities", "risks", "next_steps")
MALFORMED = "the model's answer did not match the expected format"
NO_CLAIMS = "no sentence in the analysed sections cites this source"


class NothingToAnalyse(Exception):
    """The report has no completed section."""


class AnalysisInput(TypedDict):
    report_id: str
    user_id: str


class AnalysisOutput(TypedDict):
    analysis_id: str
    report_hash: str
    result: AnalysisResult


class AnalysisState(TypedDict, total=False):
    report_id: str
    user_id: str
    snapshot: ReportSnapshot
    report_hash: str
    # Written by parallel `Send` branches, so they need a merging reducer (critical-patterns.md).
    section_sentiments: Annotated[list[SectionSentiment], operator.add]
    source_sentiments: Annotated[list[SourceSentiment], operator.add]
    missing: Annotated[list[Missing], operator.add]
    overall: OverallSentiment | None
    recommendations: RecommendationsAnswer
    dropped_items: int
    analysis_id: str
    result: AnalysisResult


class SectionTask(TypedDict):
    report_id: str
    topic: str
    section: SectionSnapshot


class SourceTask(TypedDict):
    report_id: str
    topic: str
    sources: list[SourceSnapshot]


Sessions = async_sessionmaker[AsyncSession]


def build_analysis_graph(sessions: Sessions | None = None) -> CompiledStateGraph:
    """The compiled analysis graph. `sessions` defaults to the app's session factory."""

    def session() -> AsyncSession:
        return (sessions or get_sessionmaker())()

    async def load_report(state: AnalysisState) -> dict[str, Any]:
        async with session() as s:
            snapshot = await store.load_snapshot(
                s, uuid.UUID(state["user_id"]), uuid.UUID(state["report_id"])
            )
        if not snapshot.analysed:
            raise NothingToAnalyse(state["report_id"])
        unclaimed = [src.label for src in snapshot.sources if not src.claims]
        return {
            "snapshot": snapshot,
            "report_hash": store.report_hash(snapshot),
            "missing": [Missing(part=f"source:{label}", reason=NO_CLAIMS) for label in unclaimed],
        }

    async def persist(state: AnalysisState) -> dict[str, Any]:
        result = assemble_result(state)
        async with session() as s:
            analysis_id = await store.save_analysis(
                s, uuid.UUID(state["report_id"]), state["report_hash"], result
            )
        logger.info(
            "analysis saved report_id=%s analysis_id=%s sections=%d sources=%d items=%d "
            "dropped=%d missing=%d",
            state["report_id"],
            analysis_id,
            len(result.sections),
            len(result.sources),
            sum(len(getattr(result.recommendations, c)) for c in CATEGORIES),
            result.dropped_items,
            len(result.missing),
        )
        return {"analysis_id": str(analysis_id), "result": result}

    builder = StateGraph(AnalysisState, input_schema=AnalysisInput, output_schema=AnalysisOutput)
    builder.add_node("load_report", load_report)
    builder.add_node("section_sentiment", section_sentiment, input_schema=SectionTask)
    builder.add_node("source_sentiment", source_sentiment, input_schema=SourceTask)
    # defer: run once, after every Send branch has finished.
    builder.add_node("overall_sentiment", overall_sentiment, defer=True)
    builder.add_node("recommendations", recommendations)
    builder.add_node("validate_refs", validate_refs_node)
    builder.add_node("persist", persist)
    builder.add_edge(START, "load_report")
    builder.add_conditional_edges("load_report", fan_out, ["section_sentiment", "source_sentiment"])
    builder.add_edge("section_sentiment", "overall_sentiment")
    builder.add_edge("source_sentiment", "overall_sentiment")
    builder.add_edge("overall_sentiment", "recommendations")
    builder.add_edge("recommendations", "validate_refs")
    builder.add_edge("validate_refs", "persist")
    builder.add_edge("persist", END)
    return builder.compile(name="analysis")


def fan_out(state: AnalysisState) -> list[Send]:
    """One `Send` per completed section, one per batch of cited sources that have claims."""
    snapshot = state["snapshot"]
    base = {"report_id": state["report_id"], "topic": snapshot.topic}
    with_claims = [src for src in snapshot.sources if src.claims]
    return [
        Send("section_sentiment", SectionTask(**base, section=section))
        for section in snapshot.analysed
    ] + [
        Send("source_sentiment", SourceTask(**base, sources=with_claims[i : i + SOURCE_BATCH]))
        for i in range(0, len(with_claims), SOURCE_BATCH)
    ]


async def section_sentiment(task: SectionTask) -> dict[str, Any]:
    section = task["section"]
    answer, failure = await _ask(
        SECTION_SENTIMENT_PROMPT,
        "fast",
        SentimentAnswer,
        {"topic": _topic(task["topic"]), "section": _section_block(section)},
        task["report_id"],
    )
    if answer is None:
        return {"missing": [Missing(part=f"section:{section.id}", reason=failure)]}
    sentiment = SectionSentiment(
        section_id=str(section.id), sentiment=answer.sentiment, rationale=answer.rationale
    )
    return {"section_sentiments": [sentiment]}


async def source_sentiment(task: SourceTask) -> dict[str, Any]:
    batch = [src.label for src in task["sources"]]
    answers, failure = await _ask(
        SOURCE_SENTIMENT_PROMPT,
        "fast",
        SourceSentimentAnswers,
        {"topic": _topic(task["topic"]), "sources": "\n".join(map(_source_block, task["sources"]))},
        task["report_id"],
    )
    rated: dict[str, SourceSentiment] = {}
    for a in answers.sources if answers is not None else []:
        label = a.label.strip()
        if label in batch and label not in rated:  # an unknown or repeated label is dropped
            rated[label] = SourceSentiment(
                label=label, sentiment=a.sentiment, rationale=a.rationale
            )
    reason = failure or "the model returned no sentiment for this source"
    return {
        "source_sentiments": list(rated.values()),
        "missing": [Missing(part=f"source:{lb}", reason=reason) for lb in batch if lb not in rated],
    }


async def overall_sentiment(state: AnalysisState) -> dict[str, Any]:
    rated = {s.section_id: s.sentiment for s in state.get("section_sentiments", [])}
    snapshot = state["snapshot"]
    sections = "\n".join(
        _section_block(s, sentiment=rated.get(str(s.id))) for s in snapshot.analysed
    )
    answer, failure = await _ask(
        OVERALL_SENTIMENT_PROMPT,
        "strong",
        OverallAnswer,
        {"topic": _topic(snapshot.topic), "sections": sections},
        state["report_id"],
    )
    if answer is None:
        return {"overall": None, "missing": [Missing(part="overall", reason=failure)]}
    return {"overall": OverallSentiment(**answer.model_dump())}


async def recommendations(state: AnalysisState) -> dict[str, Any]:
    snapshot = state["snapshot"]
    answer, failure = await _ask(
        RECOMMENDATIONS_PROMPT,
        "strong",
        RecommendationsAnswer,
        {
            "topic": _topic(snapshot.topic),
            "sections": "\n".join(_section_block(s) for s in snapshot.analysed),
            "max_items": MAX_ITEMS,
        },
        state["report_id"],
    )
    if answer is None:
        return {
            "recommendations": RecommendationsAnswer(),
            "missing": [Missing(part="recommendations", reason=failure)],
        }
    return {"recommendations": answer}


def validate_refs_node(state: AnalysisState) -> dict[str, Any]:
    kept, dropped = validate_refs(state["recommendations"], state["snapshot"])
    if dropped:
        logger.info("validate_refs report_id=%s dropped=%d", state["report_id"], dropped)
    return {"recommendations": kept, "dropped_items": dropped}


def validate_refs(
    answer: RecommendationsAnswer, snapshot: ReportSnapshot
) -> tuple[RecommendationsAnswer, int]:
    """Keep items whose refs all resolve; returns the kept items (at most `MAX_ITEMS` per
    category) and how many were dropped for a bad ref.

    An item needs at least one section id, every one an analysed section of this report, and at
    least one source label, every one cited by one of those sections.
    """
    cites = {str(s.id): set(s.source_labels) for s in snapshot.analysed}
    dropped = 0
    kept: dict[str, list[RecommendationItem]] = {}
    for category in CATEGORIES:
        items = []
        for item in getattr(answer, category):
            text = item.text.strip()
            section_ids = list(dict.fromkeys(i.strip() for i in item.section_ids))
            labels = list(dict.fromkeys(lb.strip() for lb in item.source_labels))
            allowed = set().union(*(cites.get(i, set()) for i in section_ids))
            if (
                text
                and section_ids
                and labels
                and all(i in cites for i in section_ids)
                and all(lb in allowed for lb in labels)
            ):
                items.append(
                    RecommendationItem(text=text, section_ids=section_ids, source_labels=labels)
                )
            else:
                dropped += 1
        kept[category] = items[:MAX_ITEMS]
    return RecommendationsAnswer(**kept), dropped


def assemble_result(state: AnalysisState) -> AnalysisResult:
    """The stored result, in a stable order (parallel branches finish in any order)."""
    snapshot = state["snapshot"]
    section_order = {str(s.id): s.position for s in snapshot.sections}
    source_order = {s.label: i for i, s in enumerate(snapshot.sources)}
    part_order = {f"section:{s.id}": i for i, s in enumerate(snapshot.sections)} | {
        f"source:{s.label}": len(snapshot.sections) + i for i, s in enumerate(snapshot.sources)
    }
    return AnalysisResult(
        sections=sorted(
            state.get("section_sentiments", []), key=lambda s: section_order[s.section_id]
        ),
        sources=sorted(state.get("source_sentiments", []), key=lambda s: source_order[s.label]),
        overall=state.get("overall"),
        recommendations=state.get("recommendations", RecommendationsAnswer()),
        missing=sorted(
            state.get("missing", []),
            key=lambda m: (part_order.get(m.part, len(part_order)), m.part),
        ),
        dropped_items=state.get("dropped_items", 0),
    )


async def _ask(
    prompt: ChatPromptTemplate,
    tier: Tier,
    schema: type[BaseModel],
    inputs: dict[str, Any],
    report_id: str,
) -> tuple[Any, str]:
    """One structured call: `(answer, "")`, or `(None, reason)` once it has failed for good."""
    chain = prompt | get_llm(tier, schema=schema)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            answer = await chain.ainvoke(inputs)
        except ValueError as exc:  # parse failures (OutputParserException, ValidationError)
            failure = type(exc).__name__
        except Exception as exc:  # provider error after retries and fallback: degrade
            logger.warning(
                "analysis %s call failed (%s), report_id=%s",
                schema.__name__,
                type(exc).__name__,
                report_id,
            )
            return None, f"the model call failed ({type(exc).__name__})"
        else:
            if answer is not None:
                return answer, ""
            failure = "no structured output"
        logger.warning(
            "analysis %s attempt %d/%d malformed (%s), report_id=%s",
            schema.__name__,
            attempt,
            ATTEMPTS,
            failure,
            report_id,
        )
    return None, MALFORMED


def _topic(topic: str) -> str:
    return f"<topic>{_escape(topic)}</topic>"


def _section_block(section: SectionSnapshot, *, sentiment: str | None = None) -> str:
    # Escaping stops report text from closing its own tag and posing as instructions.
    rated = f' sentiment="{sentiment}"' if sentiment else ""
    return (
        f'<section id="{section.id}" title="{_escape(section.title)}" '
        f'sources="{" ".join(section.source_labels)}"{rated}>\n'
        f"{_escape(section.content)}\n</section>"
    )


def _source_block(source: SourceSnapshot) -> str:
    claims = "\n".join(f"- {_escape(c)}" for c in source.claims[:SOURCE_CLAIMS])
    return (
        f'<source label="{_escape(source.label)}" domain="{_escape(source.domain)}" '
        f'title="{_escape(source.title or "")}">\n{claims}\n</source>'
    )


def _escape(text: str) -> str:
    return html.escape(text, quote=True)
