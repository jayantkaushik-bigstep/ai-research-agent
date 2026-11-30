"""Research graph state and the structured schemas its nodes exchange (RP-9).

`sections` and `sources` are dicts merged key by key, so parallel `Send` section workers each
add their own entry and a re-run section replaces only its own key (CLAUDE.md Contract 2).
"""

import uuid
from typing import Annotated, Literal, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel, Field

from app.db.models import ClaimVerdict as Verdict
from app.db.models import SectionStatus


def merge_by_key[V](left: dict[str, V], right: dict[str, V | None]) -> dict[str, V]:
    """LangGraph reducer: keys in `right` replace the same keys in `left`; others are kept.

    A `None` value removes its key, which is how a removed section leaves the state.
    """
    merged = {**left, **right}
    return {key: value for key, value in merged.items() if value is not None}


class OutlineSection(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    title: str
    subtopics: list[str] = Field(description="2-4 subtopics the section covers")
    queries: list[str] = Field(description="2-3 web search queries for the section")


class Outline(BaseModel):
    # Counts are not enforced here: plan_outline clamps them (an over-long LLM answer is
    # trimmed, not rejected).
    sections: list[OutlineSection] = Field(description="4-8 report sections, in order")


class Evidence(BaseModel):
    """A passage the writer may cite. `source_key` (URL hash) attaches at read time."""

    id: str
    source_key: str
    text: str


class DraftSentence(BaseModel):
    text: str
    evidence_ids: list[str]


class ClaimVerdict(BaseModel):
    """The judge's verdict on the sentence at `index` of a section draft.

    After verify, `verdicts` holds exactly one entry per surviving sentence, `index` pointing into
    the current `sentences` (removed sentences leave no entry), and each verdict judges the exact
    text it points at.
    """

    index: int = Field(ge=0)
    verdict: Verdict
    note: str | None = None


class SectionDraft(BaseModel):
    section_id: str
    title: str
    sentences: list[DraftSentence] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    verdicts: list[ClaimVerdict] = Field(default_factory=list)
    # source_key -> share of this section's judged claims citing the source that held up
    # (supported 1, partial 0.5, unsupported 0; unverified claims don't count). Set by verify;
    # the feedback router reads it to find weak sources for `replace_sources`.
    source_support: dict[str, float] = Field(default_factory=dict)
    status: SectionStatus = SectionStatus.pending
    note: str | None = None


class Candidate(BaseModel):
    """A search result the read node may fetch (normalized URL). Never cited: only a page that
    was fetched successfully becomes a `SourceRecord`."""

    url: str
    domain: str
    title: str | None = None


class SourceRecord(BaseModel):
    """A successfully fetched page, keyed in state by `source_key`. Labels are assigned later."""

    source_key: str
    url: str
    domain: str
    title: str | None = None


class FeedbackAction(BaseModel):
    action: Literal[
        "edit_section",
        "add_section",
        "remove_section",
        "replace_sources",
        "done",
        "needs_clarification",
    ]
    section_ids: list[str] = Field(default_factory=list)
    instructions: str = ""
    # add_section only: the new section's title and its 0-based place in the outline.
    title: str = ""
    position: int | None = Field(default=None, ge=0)


class FeedbackRequest(BaseModel):
    """What the user sent at the feedback pause (RP-16): a change request in their own words,
    optionally for one section (the UI's per-section box), or `done` to finalize."""

    message: str = ""
    section_id: str | None = None
    action: Literal["done"] | None = None


class ResearchState(TypedDict, total=False):
    # The report's owner. Persistence (assemble, RP-14) writes only to a report this user owns.
    user_id: str
    report_id: str
    topic: str
    outline: Outline
    sections: Annotated[dict[str, SectionDraft], merge_by_key]
    sources: Annotated[dict[str, SourceRecord], merge_by_key]
    feedback_request: FeedbackRequest
    feedback: FeedbackAction
    # The router's question when it couldn't tell what a request meant; None otherwise.
    clarification: str | None


# Every non-builtin type that can sit in the research graph's state (the parent graph and the
# section worker), and so in its checkpoints. The checkpointer only loads these back (see
# `checkpoint_serde` below): a type missing here would come back from a checkpoint as a
# plain dict, so a new state model or enum must be added in the same change.
CHECKPOINT_TYPES: tuple[type, ...] = (
    OutlineSection,
    Outline,
    Evidence,
    DraftSentence,
    ClaimVerdict,
    SectionDraft,
    Candidate,
    SourceRecord,
    FeedbackAction,
    FeedbackRequest,
    Verdict,
    SectionStatus,
)


def checkpoint_serde() -> JsonPlusSerializer:
    """LangGraph's serializer, loading back only the research state's own types (and its
    built-in safe ones). Without an explicit list LangGraph loads any type with a warning that
    this "will be blocked in a future version", which would stop paused reports resuming after an
    upgrade; with it, an unexpected type in a checkpoint is never imported. Every checkpointer
    for this graph must use it, including the API's, which reads paused reports' checkpoints.
    Lives here rather than in graph.py so the API can use it without importing the nodes."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)
