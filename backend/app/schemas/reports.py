"""Request and response bodies of the reports API (RP-21).

Shapes follow what the web already reads (`web/src/api/reports.ts`, RP-25/RP-28/RP-29). Ids are
UUIDs everywhere, outline section ids included; text the user sends is trimmed before its length
is checked.
"""

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.db.models import ClaimVerdict, ReportStatus, SectionStatus

TOPIC_MIN_CHARS = 5
TOPIC_MAX_CHARS = 200
FEEDBACK_MAX_CHARS = 2000
OUTLINE_MAX_SECTIONS = 8
OUTLINE_TEXT_MAX_CHARS = 500  # generous: the planner doesn't clamp string lengths
OUTLINE_MAX_ITEMS = 10  # subtopics or queries per section

Topic = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=TOPIC_MIN_CHARS, max_length=TOPIC_MAX_CHARS
    ),
]
FeedbackMessage = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=FEEDBACK_MAX_CHARS)
]
OutlineText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=OUTLINE_TEXT_MAX_CHARS),
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewReport(_Strict):
    """`POST /api/reports`"""

    topic: Topic


class ReportSummary(BaseModel):
    """One row of the dashboard (`GET /api/reports`), and the body of `POST /api/reports`."""

    id: uuid.UUID
    topic: str
    status: ReportStatus
    created_at: datetime
    updated_at: datetime


class OutlineSection(_Strict):
    """One section of the outline. Keep the `id` of a planned section; an added section may
    leave it out (any id that isn't in the planned outline is replaced by a fresh one). Its
    queries may be empty: the worker derives them from the title."""

    id: uuid.UUID | None = None
    title: OutlineText
    subtopics: list[OutlineText] = Field(default_factory=list, max_length=OUTLINE_MAX_ITEMS)
    queries: list[OutlineText] = Field(default_factory=list, max_length=OUTLINE_MAX_ITEMS)


class Outline(_Strict):
    """The planned outline (in `GET /api/reports/{id}` while it awaits approval), and the body
    of `POST …/outline`: the approved, possibly edited, outline in report order."""

    sections: list[OutlineSection] = Field(min_length=1, max_length=OUTLINE_MAX_SECTIONS)

    @model_validator(mode="after")
    def _unique_ids(self) -> "Outline":
        ids = [s.id for s in self.sections if s.id is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("Section ids must be unique")
        return self


class ReportClaim(BaseModel):
    id: uuid.UUID
    sentence: str
    source_label: str
    verdict: ClaimVerdict
    note: str | None


class ReportSection(BaseModel):
    id: uuid.UUID
    position: int
    title: str
    # Markdown with [n] citation markers: untrusted LLM output, rendered without raw HTML.
    content: str
    version: int
    status: SectionStatus
    source_labels: list[str]
    claims: list[ReportClaim]


class ReportSource(BaseModel):
    """A cited source. Only fetched pages get a label, and only labelled ones are listed."""

    id: uuid.UUID
    label: str
    url: str
    domain: str
    title: str | None


class ReportDetail(ReportSummary):
    """`GET /api/reports/{id}`"""

    kb_ingested: bool
    sections: list[ReportSection]
    sources: list[ReportSource]
    # The feedback router's question while the report waits for an answer to it
    # (`awaiting_feedback` after an unclear request); null otherwise. Plain text.
    clarification: str | None
    # The outline waiting for approval while the report is `awaiting_outline`; null otherwise.
    outline: Outline | None


class Feedback(_Strict):
    """`POST …/feedback`: a change request for one section (`section_id`) or the whole report."""

    message: FeedbackMessage
    section_id: uuid.UUID | None = None


class SectionVersion(BaseModel):
    """One item of `GET …/sections/{sid}/versions`, oldest first."""

    version: int
    content: str
    change_request: str | None
    created_at: datetime


class Quota(BaseModel):
    """`GET /api/quota`: today's report quota for the dashboard."""

    reports_used: int
    reports_per_day: int
    reset_at: datetime
