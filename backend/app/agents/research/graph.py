"""Research graph wiring and human-in-the-loop pauses (RP-15).

```
START → plan_outline → human_outline (pause) → dispatch (Send per section) → section_worker × N
      → assemble → human_feedback (pause) → route_feedback
      → done: END · unclear: ask again · remove: assemble · edit / replace sources / add: re-run
        only the target sections
section_worker: gen_queries → search → read → write → verify
                read with no usable source → broaden → search (once); still none → END
```

- **Pauses.** `human_outline` and `human_feedback` call `interrupt()`. With a checkpointer the run
  stops there, its state saved, and the caller's job ends (ADR 0003). The next job resumes it with
  `Command(resume=...)` on the same `thread_id`: the approved (possibly edited) outline, or a
  `FeedbackRequest`. LangGraph re-runs an interrupted node from its start on resume, so these nodes
  do nothing before `interrupt()` that must not happen twice.
- **Section workers** run in parallel, one `Send` per target section. Each writes only its own key
  of `sections` and `sources` (merge-by-key reducers), so parallel workers never overwrite each
  other (critical-patterns: parallel `Send` branches).
- **One broader retry.** When read finds no usable source (every page failed, was blocked or too
  short, or nothing was found), `broaden` swaps in up to three wider queries built from the
  topic, title and first subtopic (no LLM call), leaves out every URL already tried, and searches
  once more. A second empty read leaves the section `insufficient_sources`. The route looks at
  this attempt's `evidence`, not at the draft status: the first attempt's insufficient draft
  stays in the merge-by-key `sections` until `write` replaces it. Only pages read fetched and
  kept become evidence (Contract 1); `topic` and `broadened` stay inside the worker.
- **Edited outline.** Sections removed in the editor leave the state; added ones get an id and,
  when they have no queries, `gen_queries` derives them from the title and subtopics.
- **Feedback.** `route_feedback` (RP-16) turns the request into a `FeedbackAction`. `done` ends
  the run; `needs_clarification` pauses again with a question; `remove_section` goes straight to
  assemble; `edit_section`, `replace_sources` and `add_section` re-run only their target
  sections. An edit passes the previous draft and the instructions (and a higher passage cap for
  "more detail"); replacing sources leaves the weak sources' URLs and domains out of the search.
  Every other section, and every source label, is untouched (Contract 2).

`build_graph(checkpointer)` compiles the graph; `postgres_checkpointer(database_url)` opens the
`AsyncPostgresSaver` (and creates its tables) for the worker, with `checkpoint_serde()` (defined in
`state.py`, so the API can read checkpoints without importing the nodes), which loads back only
the state types listed in `state.CHECKPOINT_TYPES`. API names checked against the
installed langgraph 1.2.24 / langgraph-checkpoint-postgres 3.2.1.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, NotRequired, TypedDict

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer, Send, interrupt
from sqlalchemy.engine import make_url

from app.agents.research.nodes.assemble import assemble_report
from app.agents.research.nodes.feedback import (
    DETAIL_MAX_PASSAGES,
    route_feedback,
    wants_more_detail,
    weak_sources,
)
from app.agents.research.nodes.plan import plan_outline
from app.agents.research.nodes.read import read_section
from app.agents.research.nodes.search import search_section
from app.agents.research.nodes.verify import verify_section
from app.agents.research.nodes.write import write_section
from app.agents.research.state import (
    Candidate,
    Evidence,
    FeedbackRequest,
    Outline,
    OutlineSection,
    ResearchState,
    SectionDraft,
    SourceRecord,
    checkpoint_serde,
    merge_by_key,
)

MAX_DERIVED_QUERIES = 3


# ---------------------------------------------------------------- section worker


class SectionState(TypedDict):
    report_id: NotRequired[str]
    topic: NotRequired[str]  # the report topic, for broadened queries
    section: OutlineSection
    previous: NotRequired[SectionDraft]
    instructions: NotRequired[str]
    max_passages: NotRequired[int]  # read's cap, raised for a "more detail" edit
    exclude_urls: NotRequired[list[str]]  # search skips these (replace_sources)
    exclude_domains: NotRequired[list[str]]
    candidates: NotRequired[list[Candidate]]
    evidence: NotRequired[list[Evidence]]
    broadened: NotRequired[bool]  # the one broader retry has been used
    sections: NotRequired[Annotated[dict[str, SectionDraft], merge_by_key]]
    sources: NotRequired[Annotated[dict[str, SourceRecord], merge_by_key]]


class SectionOutput(TypedDict, total=False):
    """What a worker hands back to the research graph: its own section and the pages it read."""

    sections: Annotated[dict[str, SectionDraft], merge_by_key]
    sources: Annotated[dict[str, SourceRecord], merge_by_key]


def gen_queries(state: SectionState) -> dict[str, OutlineSection]:
    """Planned queries are kept. A section added in the outline editor has none: derive them
    from its title and subtopics (no LLM call)."""
    section = state["section"]
    if section.queries:
        return {}
    queries = [section.title] + [f"{section.title} {s}" for s in section.subtopics]
    unique = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
    return {"section": section.model_copy(update={"queries": unique[:MAX_DERIVED_QUERIES]})}


def broader_queries(topic: str, section: OutlineSection, used: list[str]) -> list[str]:
    """Up to `MAX_DERIVED_QUERIES` wider queries for a retry, none of them already searched."""
    first = section.subtopics[0] if section.subtopics else ""
    queries = [f"{topic} {section.title}", section.title, f"{topic} {section.title} {first}"]
    seen = {" ".join(q.split()).casefold() for q in used}
    fresh: list[str] = []
    for query in (" ".join(q.split()) for q in queries):
        if query and query.casefold() not in seen:
            seen.add(query.casefold())
            fresh.append(query)
    return fresh[:MAX_DERIVED_QUERIES]


def broaden(state: SectionState) -> dict[str, Any]:
    """Set up the one retry after a read with no usable source (no LLM call): wider queries,
    and every URL already tried left out of the search."""
    section = state["section"]
    queries = broader_queries(state.get("topic", ""), section, section.queries)
    tried = [c.url for c in state.get("candidates", [])]
    exclude = list(dict.fromkeys([*state.get("exclude_urls", []), *tried]))
    return {
        "section": section.model_copy(update={"queries": queries}),
        "exclude_urls": exclude,
        "broadened": True,
    }


def _after_read(state: SectionState) -> str:
    # Route on this attempt's evidence, never on the draft status: an earlier attempt's
    # insufficient draft stays in `sections` (merge-by-key) until write replaces it.
    if state.get("evidence"):
        return "write"
    if not state.get("broadened") and broader_queries(
        state.get("topic", ""), state["section"], state["section"].queries
    ):
        return "broaden"
    return END


async def _verify(state: SectionState) -> dict[str, dict[str, SectionDraft]]:
    draft = state["sections"][state["section"].id]
    return await verify_section({"report_id": state.get("report_id", ""), "section": draft})


def build_section_graph() -> CompiledStateGraph:
    graph = StateGraph(SectionState, output_schema=SectionOutput)
    graph.add_node("gen_queries", gen_queries)
    graph.add_node("broaden", broaden)
    graph.add_node("search", search_section)
    graph.add_node("read", read_section)
    graph.add_node("write", write_section)
    graph.add_node("verify", _verify)
    graph.add_edge(START, "gen_queries")
    graph.add_edge("gen_queries", "search")
    graph.add_edge("search", "read")
    graph.add_conditional_edges("read", _after_read, ["write", "broaden", END])
    graph.add_edge("broaden", "search")
    graph.add_edge("write", "verify")
    graph.add_edge("verify", END)
    return graph.compile()


# ---------------------------------------------------------------- research graph


def human_outline(state: ResearchState) -> dict[str, Any]:
    """Pause until the user approves the outline, possibly edited. Resume value: an `Outline`."""
    answer = interrupt({"type": "outline", "outline": state["outline"].model_dump()})
    outline = Outline.model_validate(answer)
    if not outline.sections:
        raise ValueError("The approved outline has no sections")
    kept = {s.id for s in outline.sections}
    stale = {key: None for key in state.get("sections", {}) if key not in kept}
    return {"outline": outline, "sections": stale}


def human_feedback(state: ResearchState) -> dict[str, FeedbackRequest]:
    """Pause until the user acts on the report. Resume value: a `FeedbackRequest`
    (`{"message", "section_id"?}`, or `{"action": "done"}` to finalize). The pause carries the
    router's clarification question when the last request was unclear."""
    answer = interrupt(
        {
            "type": "feedback",
            "report_id": state.get("report_id"),
            "clarification": state.get("clarification"),
        }
    )
    return {"feedback_request": FeedbackRequest.model_validate(answer)}


def _worker_input(state: ResearchState, section: OutlineSection, **extra: Any) -> Send:
    return Send(
        "section_worker",
        {
            "report_id": state.get("report_id", ""),
            "topic": state.get("topic", ""),
            "section": section,
            **extra,
        },
    )


def dispatch_all(state: ResearchState) -> list[Send]:
    return [_worker_input(state, s) for s in state["outline"].sections]


def after_feedback(state: ResearchState) -> str | list[Send]:
    """Where a routed feedback action goes. Only target sections are re-run (Contract 2)."""
    feedback = state["feedback"]
    if feedback.action == "done":
        return END
    if feedback.action == "needs_clarification":
        return "human_feedback"
    if feedback.action == "remove_section":
        return "assemble"  # nothing to research: assemble drops the removed sections

    drafts = state.get("sections", {})
    sources = state.get("sources", {})
    targets = [s for s in state["outline"].sections if s.id in set(feedback.section_ids)]
    sends = []
    for section in targets:
        extra: dict[str, Any] = {}
        if feedback.action == "edit_section":
            extra["instructions"] = feedback.instructions
            if section.id in drafts:
                extra["previous"] = drafts[section.id]
            if wants_more_detail(feedback.instructions):
                extra["max_passages"] = DETAIL_MAX_PASSAGES
        elif feedback.action == "replace_sources":
            extra["instructions"] = feedback.instructions
            if section.id in drafts:
                urls, domains = weak_sources(drafts[section.id], sources)
                extra |= {"exclude_urls": urls, "exclude_domains": domains}
        sends.append(_worker_input(state, section, **extra))
    return sends or "human_feedback"


def build_graph(
    checkpointer: Checkpointer = None,
    *,
    assemble: Callable[..., Any] = assemble_report,
) -> CompiledStateGraph:
    """The research graph. Pauses need a checkpointer; `assemble` is replaceable for tests."""
    graph = StateGraph(ResearchState)
    graph.add_node("plan_outline", plan_outline)
    graph.add_node("human_outline", human_outline)
    graph.add_node("section_worker", build_section_graph())
    graph.add_node("assemble", assemble)
    graph.add_node("human_feedback", human_feedback)
    graph.add_node("route_feedback", route_feedback)
    graph.add_edge(START, "plan_outline")
    graph.add_edge("plan_outline", "human_outline")
    graph.add_conditional_edges("human_outline", dispatch_all, ["section_worker"])
    graph.add_edge("section_worker", "assemble")
    graph.add_edge("assemble", "human_feedback")
    graph.add_edge("human_feedback", "route_feedback")
    graph.add_conditional_edges(
        "route_feedback", after_feedback, ["section_worker", "assemble", "human_feedback", END]
    )
    return graph.compile(checkpointer=checkpointer)


def checkpointer_conninfo(database_url: str) -> str:
    """The app's SQLAlchemy URL (`postgresql+psycopg://…`) as a plain libpq connection string."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


@asynccontextmanager
async def postgres_checkpointer(
    database_url: str, serde: JsonPlusSerializer | None = None
) -> AsyncIterator[AsyncPostgresSaver]:
    """An `AsyncPostgresSaver` on the app database, its tables created if missing. `serde`
    defaults to the research graph's; the chat graph passes `chat_checkpoint_serde()`."""
    async with AsyncPostgresSaver.from_conn_string(
        checkpointer_conninfo(database_url), serde=serde or checkpoint_serde()
    ) as saver:
        await saver.setup()
        yield saver
