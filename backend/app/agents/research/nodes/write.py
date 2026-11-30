"""write_section node (RP-12): a section's evidence → a cited `SectionDraft` from the strong LLM.

Input (one `Send` payload of the section worker, wired by T15), a `WriteInput`:
- `section`: the `OutlineSection` being written.
- `evidence`: the passages the read node selected (T11), each with an id and `source_key`. A
  section with no evidence is marked `insufficient_sources` by the read node and never reaches
  this node.
- `previous` and `instructions` (optional, edit mode for T16's `edit_section`): the earlier draft
  and the user's revision request, both passed to the LLM as delimited data.

Output: `{"sections": {section_id: SectionDraft}}`, merged into `ResearchState.sections`.

No citation, no claim (CLAUDE.md Contract 1): a sentence whose evidence ids are empty or not in
the given evidence is dropped, and the draft keeps only the evidence actually cited, so every id
maps to a `source_key`. Fewer than `MIN_SENTENCES` surviving sentences → status `weak`.

A malformed answer is retried once; a second failure raises `WritingError`, which fails the run
(the user can Retry). Provider errors are retried and fall back inside `get_llm`.
"""

import html
import logging
from typing import NotRequired, TypedDict

from pydantic import BaseModel

from app.agents.research.prompts import WRITE_PROMPT
from app.agents.research.state import DraftSentence, Evidence, OutlineSection, SectionDraft
from app.db.models import SectionStatus
from app.providers.llm import get_llm

logger = logging.getLogger(__name__)

MIN_SENTENCES = 3
ATTEMPTS = 2  # one retry


class WritingError(Exception):
    """The section could not be written (malformed LLM output twice)."""


class WriteInput(TypedDict):
    section: OutlineSection
    evidence: list[Evidence]
    report_id: NotRequired[str]
    previous: NotRequired[SectionDraft]
    instructions: NotRequired[str]


class SectionSentences(BaseModel):
    """The writer's structured answer."""

    sentences: list[DraftSentence]


async def write_section(state: WriteInput) -> dict[str, dict[str, SectionDraft]]:
    section = state["section"]
    evidence = state["evidence"]
    inputs = {
        "section": _section_block(section),
        "evidence": "\n".join(_evidence_block(e) for e in evidence),
        "revision": _revision_block(state.get("previous"), state.get("instructions", "")),
    }

    chain = WRITE_PROMPT | get_llm("strong", schema=SectionSentences)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            answer = await chain.ainvoke(inputs)
            if answer is None:  # the model answered without calling the schema tool
                raise ValueError("no structured output")
            break
        except ValueError as exc:  # parse failures (OutputParserException, ValidationError)
            # Ids only: evidence and section text are untrusted / user content (Contract 6).
            logger.warning(
                "write_section attempt %d/%d malformed (%s), report_id=%s section_id=%s",
                attempt,
                ATTEMPTS,
                type(exc).__name__,
                state.get("report_id"),
                section.id,
            )
    else:
        raise WritingError(f"LLM returned a malformed section {ATTEMPTS} times")

    draft = validate_draft(section, evidence, answer.sentences)
    return {"sections": {section.id: draft}}


def validate_draft(
    section: OutlineSection, evidence: list[Evidence], sentences: list[DraftSentence]
) -> SectionDraft:
    """Keep only sentences citing known evidence ids; keep only the evidence they cite."""
    by_id = {e.id: e for e in evidence}
    kept: list[DraftSentence] = []
    for sentence in sentences:
        text = sentence.text.strip()
        ids = list(dict.fromkeys(i.strip() for i in sentence.evidence_ids))  # dedupe, in order
        if text and ids and all(i in by_id for i in ids):
            kept.append(DraftSentence(text=text, evidence_ids=ids))
    cited = {i for s in kept for i in s.evidence_ids}
    return SectionDraft(
        section_id=section.id,
        title=section.title,
        sentences=kept,
        evidence=[e for e in evidence if e.id in cited],
        status=SectionStatus.ready if len(kept) >= MIN_SENTENCES else SectionStatus.weak,
    )


def _section_block(section: OutlineSection) -> str:
    subtopics = "\n".join(f"- {_escape(s)}" for s in section.subtopics)
    return f"<section>\nTitle: {_escape(section.title)}\nSubtopics:\n{subtopics}\n</section>"


def _evidence_block(e: Evidence) -> str:
    # Escaping stops a passage from closing its own tag and posing as instructions.
    return (
        f'<evidence id="{_escape(e.id)}" source="{_escape(e.source_key)}">'
        f"{_escape(e.text)}</evidence>"
    )


def _revision_block(previous: SectionDraft | None, instructions: str) -> str:
    if previous is None:
        return ""
    draft = "\n".join(
        f"{_escape(s.text)} {s.evidence_ids}" for s in previous.sentences
    )  # ids are ours (validated last time), so the LLM can keep its citations
    return (
        f"\n\n<previous_draft>\n{draft}\n</previous_draft>"
        f"\n\n<instructions>{_escape(instructions)}</instructions>"
    )


def _escape(text: str) -> str:
    return html.escape(text, quote=True)
