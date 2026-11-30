"""Schemas of the analysis graph (RP-36): the report snapshot it reads, the LLM answers it asks
for, and the result stored in `analyses.result`.

Sentiment labels are a closed set (`positive`, `neutral`, `negative`). The LLM answer schemas use
the same `Literal`, so a model answer with any other label fails validation and that part is
reported as missing instead of being stored.
"""

import uuid
from typing import Literal

from pydantic import BaseModel, Field

Sentiment = Literal["positive", "neutral", "negative"]


# ------------------------------------------------------------------ report snapshot (input)


class SectionSnapshot(BaseModel):
    id: uuid.UUID
    position: int
    title: str
    content: str
    version: int
    status: str
    # Labels of the sources this section cites, from `section_sources` (sorted).
    source_labels: list[str]


class SourceSnapshot(BaseModel):
    label: str
    url: str
    domain: str
    title: str | None = None
    # The report's sentences citing this source (claims of the current section versions). The
    # source page text isn't stored (RP-14), so a source is judged by what the report draws
    # from it.
    claims: list[str] = []


class ReportSnapshot(BaseModel):
    """What the analysis reads. `sections` holds every section of the report (in order) so the
    report hash covers them all; `analysed` and `cited` pick out what the LLM sees."""

    report_id: uuid.UUID
    topic: str
    sections: list[SectionSnapshot]
    sources: list[SourceSnapshot]  # labelled sources cited by at least one analysed section

    @property
    def analysed(self) -> list[SectionSnapshot]:
        return [s for s in self.sections if is_completed(s)]


def is_completed(section: SectionSnapshot) -> bool:
    """A section the analysis covers: written (`ready` or `weak`) and not empty."""
    return section.status in {"ready", "weak"} and bool(section.content.strip())


# ------------------------------------------------------------------------- LLM answers


class SentimentAnswer(BaseModel):
    sentiment: Sentiment
    rationale: str = Field(description="One or two sentences on why")


class SourceSentimentAnswer(BaseModel):
    label: str = Field(description="The source label, e.g. S3")
    sentiment: Sentiment
    rationale: str = Field(description="One sentence on why")


class SourceSentimentAnswers(BaseModel):
    sources: list[SourceSentimentAnswer]


class OverallAnswer(BaseModel):
    sentiment: Sentiment
    justification: str = Field(description="Two to four sentences grounded in the sections")


class RecommendationItem(BaseModel):
    text: str
    section_ids: list[str] = Field(description="Ids of the sections this item is drawn from")
    source_labels: list[str] = Field(description="Labels (S1, S2, ...) of the sources it rests on")


class RecommendationsAnswer(BaseModel):
    takeaways: list[RecommendationItem] = Field(default_factory=list)
    opportunities: list[RecommendationItem] = Field(default_factory=list)
    risks: list[RecommendationItem] = Field(default_factory=list)
    next_steps: list[RecommendationItem] = Field(default_factory=list)


# ------------------------------------------------------------------ stored result (output)


class SectionSentiment(BaseModel):
    section_id: str
    sentiment: Sentiment
    rationale: str


class SourceSentiment(BaseModel):
    label: str
    sentiment: Sentiment
    rationale: str


class OverallSentiment(BaseModel):
    sentiment: Sentiment
    justification: str


class Missing(BaseModel):
    """A part the analysis could not produce. `part` is `section:<id>`, `source:<label>`,
    `overall` or `recommendations`; `reason` is ours, never model or report text."""

    part: str
    reason: str


class AnalysisResult(BaseModel):
    """`analyses.result`. A part that failed is absent (or `None`) and listed in `missing`."""

    sections: list[SectionSentiment] = Field(default_factory=list)
    sources: list[SourceSentiment] = Field(default_factory=list)
    overall: OverallSentiment | None = None
    recommendations: RecommendationsAnswer = Field(default_factory=RecommendationsAnswer)
    missing: list[Missing] = Field(default_factory=list)
    # Recommendation items removed by validate_refs because a ref was unknown.
    dropped_items: int = 0
