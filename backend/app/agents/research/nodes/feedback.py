"""route_feedback node (RP-16): turn the user's feedback into a `FeedbackAction`.

Input: the research state after the `human_feedback` pause, with the user's `feedback_request`
(`{"message", "section_id"?}` from the UI, or `{"action": "done"}` to finalize). Output: the
`feedback` action, the `clarification` question (None unless one is needed) and, for add and
remove, the updated `outline` (and the removed drafts).

- `done` finalizes, no LLM call.
- **An explicit `section_id` overrides the classifier** (the UI's per-section box): the request is
  an `edit_section` of that section, or `replace_sources` when it asks for other sources. No LLM
  call. An id that isn't in the outline asks for clarification.
- Otherwise the fast LLM classifies the request against the section ids and titles. Section ids
  it returns that aren't in the outline are ignored; an action left with no valid target, an
  answer that doesn't parse twice, or an empty request becomes `needs_clarification` with a
  question for the user. Provider errors propagate (the run fails and can be retried).
- `add_section` inserts a new section (no subtopics or queries yet: `gen_queries` derives them)
  after the chosen section, or at the end; `remove_section` drops sections from the outline and
  their drafts from the state (other sections, and every source label, stay as they are).

The request is user text and the titles come from the user's outline: both go into the prompt
inside delimiters, and logs carry ids and the action only (Contract 6).
"""

import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agents.research.prompts import FEEDBACK_PROMPT
from app.agents.research.state import (
    FeedbackAction,
    FeedbackRequest,
    Outline,
    OutlineSection,
    ResearchState,
    SectionDraft,
    SourceRecord,
)
from app.providers.llm import get_llm

logger = logging.getLogger(__name__)

ATTEMPTS = 2  # one retry for an answer that doesn't parse
WEAK_SUPPORT = 0.5  # a source whose claims held up less than this is "weak" (verify's ratio)
DETAIL_MAX_PASSAGES = 20  # instead of read's MAX_PASSAGES (12) for a "more detail" edit

GENERIC_QUESTION = (
    "Which section would you like to change, and what should change? You can also leave "
    "feedback on a single section from that section's own box."
)
EMPTY_OUTLINE_QUESTION = "A report needs at least one section. Which sections should stay?"
UNKNOWN_SECTION_QUESTION = (
    "That section is no longer in the report. Which section would you like to change?"
)

_MORE_DETAIL = re.compile(
    r"\b(more detail|more details|in depth|in-depth|more depth|deeper|elaborate|expand|"
    r"longer|more examples|more data|more numbers|more specific)\b",
    re.IGNORECASE,
)
_OTHER_SOURCES = re.compile(
    r"\b(different|other|new|better|more reliable|more trustworthy|replace|change)\b"
    r"[\w\s,'-]{0,30}\bsources?\b",
    re.IGNORECASE,
)


class FeedbackDecision(BaseModel):
    """The classifier's structured answer."""

    action: Literal[
        "edit_section",
        "add_section",
        "remove_section",
        "replace_sources",
        "done",
        "needs_clarification",
    ]
    section_ids: list[str] = Field(
        default_factory=list, description="Ids of the sections the request is about"
    )
    instructions: str = Field(default="", description="The requested change, restated briefly")
    question: str | None = Field(
        default=None, description="needs_clarification only: one short question for the user"
    )
    new_section_title: str | None = Field(default=None, description="add_section only")
    insert_after: str | None = Field(
        default=None, description="add_section only: id of the preceding section, or null"
    )


def wants_more_detail(text: str) -> bool:
    return bool(_MORE_DETAIL.search(text))


def wants_other_sources(text: str) -> bool:
    return bool(_OTHER_SOURCES.search(text))


def weak_sources(
    draft: SectionDraft, sources: dict[str, SourceRecord]
) -> tuple[list[str], list[str]]:
    """(urls, domains) to leave out when a section's sources are replaced.

    The sources whose claims held up less than WEAK_SUPPORT; when verify judged none of them
    weak (or didn't run), every source the section cites, since the user asked for others.
    """
    weak = [key for key, ratio in draft.source_support.items() if ratio < WEAK_SUPPORT]
    keys = weak or list(dict.fromkeys(e.source_key for e in draft.evidence))
    records = [sources[k] for k in keys if k in sources]
    return (
        list(dict.fromkeys(r.url for r in records)),
        list(dict.fromkeys(r.domain for r in records)),
    )


def _clarify(question: str) -> dict[str, Any]:
    return {
        "feedback": FeedbackAction(action="needs_clarification", instructions=question),
        "clarification": question,
    }


def _explicit(request: FeedbackRequest, outline: Outline) -> FeedbackAction | None:
    if request.section_id not in {s.id for s in outline.sections}:
        return None
    action = "replace_sources" if wants_other_sources(request.message) else "edit_section"
    return FeedbackAction(
        action=action, section_ids=[request.section_id], instructions=request.message.strip()
    )


def _from_decision(decision: FeedbackDecision, outline: Outline, message: str) -> FeedbackAction:
    known = [s.id for s in outline.sections]
    ids = [i for i in dict.fromkeys(decision.section_ids) if i in known]
    instructions = decision.instructions.strip() or message.strip()
    question = (decision.question or "").strip() or GENERIC_QUESTION
    if decision.action == "done":
        return FeedbackAction(action="done")
    if decision.action == "add_section":
        title = (decision.new_section_title or "").strip()
        if not title:
            return FeedbackAction(action="needs_clarification", instructions=question)
        position = (
            known.index(decision.insert_after) + 1 if decision.insert_after in known else None
        )
        return FeedbackAction(
            action="add_section", title=title, position=position, instructions=instructions
        )
    if decision.action in ("edit_section", "replace_sources", "remove_section") and ids:
        return FeedbackAction(action=decision.action, section_ids=ids, instructions=instructions)
    return FeedbackAction(action="needs_clarification", instructions=question)


async def _classify(state: ResearchState, request: FeedbackRequest) -> FeedbackAction:
    outline = state["outline"]
    sections = "\n".join(f"- id={s.id} title={s.title}" for s in outline.sections)
    chain = FEEDBACK_PROMPT | get_llm("fast", schema=FeedbackDecision)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            decision = await chain.ainvoke({"sections": sections, "request": request.message})
            if decision is None:  # the model answered without calling the schema tool
                raise ValueError("no structured output")
            return _from_decision(decision, outline, request.message)
        except ValueError as exc:  # parse failures (OutputParserException, ValidationError)
            logger.warning(
                "route_feedback attempt %d/%d malformed (%s), report_id=%s",
                attempt,
                ATTEMPTS,
                type(exc).__name__,
                state.get("report_id"),
            )
    return FeedbackAction(action="needs_clarification", instructions=GENERIC_QUESTION)


def _apply(action: FeedbackAction, state: ResearchState) -> dict[str, Any]:
    """The state update for an action: the outline change for add and remove."""
    outline = state["outline"]
    if action.action == "needs_clarification":
        return _clarify(action.instructions or GENERIC_QUESTION)
    if action.action == "add_section":
        new = OutlineSection(title=action.title, subtopics=[], queries=[])
        sections = list(outline.sections)
        position = len(sections) if action.position is None else min(action.position, len(sections))
        sections.insert(position, new)
        action = action.model_copy(update={"section_ids": [new.id], "position": position})
        return {"outline": Outline(sections=sections), "feedback": action, "clarification": None}
    if action.action == "remove_section":
        remaining = [s for s in outline.sections if s.id not in set(action.section_ids)]
        if not remaining:
            return _clarify(EMPTY_OUTLINE_QUESTION)
        return {
            "outline": Outline(sections=remaining),
            "sections": {section_id: None for section_id in action.section_ids},
            "feedback": action,
            "clarification": None,
        }
    return {"feedback": action, "clarification": None}


async def route_feedback(state: ResearchState) -> dict[str, Any]:
    request = state["feedback_request"]
    if request.action == "done":
        action = FeedbackAction(action="done")
    elif request.section_id is not None:
        action = _explicit(request, state["outline"])
        if action is None:
            return _clarify(UNKNOWN_SECTION_QUESTION)
    elif not request.message.strip():
        return _clarify(GENERIC_QUESTION)
    else:
        action = await _classify(state, request)
    logger.info(
        "route_feedback: %s sections=%s report_id=%s",
        action.action,
        action.section_ids,
        state.get("report_id"),
    )
    return _apply(action, state)
