"""plan_outline node (RP-10): topic → structured `Outline` from the strong LLM.

Over-long answers are clamped (first N kept, in order), not rejected. An answer that doesn't
parse, or falls below the minimum counts, is retried once; a second failure raises
`PlanningError`, which fails the run (the user can Retry). Provider errors (rate limits,
timeouts) are retried and fall back inside `get_llm` and propagate unchanged.
"""

import logging
import uuid

from app.agents.research.prompts import PLAN_PROMPT
from app.agents.research.state import Outline, OutlineSection, ResearchState
from app.providers.llm import get_llm

logger = logging.getLogger(__name__)

TOPIC_MIN_CHARS, TOPIC_MAX_CHARS = 5, 200
MIN_SECTIONS, MAX_SECTIONS = 4, 8
MIN_SUBTOPICS, MAX_SUBTOPICS = 2, 4
MIN_QUERIES, MAX_QUERIES = 2, 3
ATTEMPTS = 2  # one retry


class PlanningError(Exception):
    """The outline could not be planned (bad topic, or malformed LLM output twice)."""


async def plan_outline(state: ResearchState) -> dict[str, Outline]:
    topic = state["topic"].strip()
    if not TOPIC_MIN_CHARS <= len(topic) <= TOPIC_MAX_CHARS:
        raise PlanningError(
            f"Topic must be {TOPIC_MIN_CHARS}-{TOPIC_MAX_CHARS} characters, got {len(topic)}"
        )

    chain = PLAN_PROMPT | get_llm("strong", schema=Outline)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            # ValueError covers the structured-output parse failures: OutputParserException
            # (bad JSON) and pydantic's ValidationError (wrong shape) both subclass it.
            return {"outline": _clamp(await chain.ainvoke({"topic": topic}))}
        except ValueError as exc:
            # The report id only: the topic and raw output are user content (Contract 6).
            logger.warning(
                "plan_outline attempt %d/%d malformed (%s), report_id=%s",
                attempt,
                ATTEMPTS,
                type(exc).__name__,
                state.get("report_id"),
            )
    raise PlanningError(f"LLM returned a malformed outline {ATTEMPTS} times")


def _clamp(outline: Outline | None) -> Outline:
    """Trim counts to their maximums, drop blank entries and assign fresh section ids.

    Raises ValueError when the answer is missing or below a minimum, so it is retried.
    """
    if outline is None:  # the model answered without calling the schema tool
        raise ValueError("no structured output")
    sections = []
    for planned in outline.sections[:MAX_SECTIONS]:
        title = planned.title.strip()
        subtopics = _non_blank(planned.subtopics)[:MAX_SUBTOPICS]
        queries = _non_blank(planned.queries)[:MAX_QUERIES]
        if not title or len(subtopics) < MIN_SUBTOPICS or len(queries) < MIN_QUERIES:
            raise ValueError("section below the minimum subtopics or queries")
        # Ids come from us, never the LLM, so they are unique and later stages can key on them.
        sections.append(
            OutlineSection(id=uuid.uuid4().hex, title=title, subtopics=subtopics, queries=queries)
        )
    if len(sections) < MIN_SECTIONS:
        raise ValueError(f"{len(sections)} sections, fewer than {MIN_SECTIONS}")
    return Outline(sections=sections)


def _non_blank(items: list[str]) -> list[str]:
    return [s for s in (item.strip() for item in items) if s]
