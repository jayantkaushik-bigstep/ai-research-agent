"""Response body of the analysis API (RP-37): the latest analysis of a report.

The public shape of what the analysis graph stores in `analyses.result` (RP-36,
`app.agents.analysis.schemas.AnalysisResult`), flattened next to the row's id, time and
staleness. The contract is written in the plan under T37; the analysis UI (T38) builds on it.

Section ids are the UUIDs `GET /api/reports/{id}` shows; source labels are its `S1`, `S2`...
Rationales, justifications and recommendation texts are LLM output: plain text, rendered without
raw HTML.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Sentiment = Literal["positive", "neutral", "negative"]


class _Out(BaseModel):
    # Defaults fill a part an older stored result lacks; the response always has every field,
    # so the schema marks them required (non-optional in the generated web types).
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class SectionSentiment(BaseModel):
    section_id: uuid.UUID
    sentiment: Sentiment
    rationale: str


class SourceSentiment(BaseModel):
    label: str
    sentiment: Sentiment
    rationale: str


class OverallSentiment(BaseModel):
    sentiment: Sentiment
    justification: str


class Recommendation(BaseModel):
    text: str
    section_ids: list[uuid.UUID]
    source_labels: list[str]


class Recommendations(_Out):
    takeaways: list[Recommendation] = Field(default_factory=list)
    opportunities: list[Recommendation] = Field(default_factory=list)
    risks: list[Recommendation] = Field(default_factory=list)
    next_steps: list[Recommendation] = Field(default_factory=list)


class MissingPart(BaseModel):
    """A part the analysis couldn't produce: `section:<id>`, `source:<label>`, `overall` or
    `recommendations`. `reason` is the app's own text, never the model's."""

    part: str
    reason: str


class Analysis(_Out):
    """`GET /api/reports/{id}/analysis` (null when the report was never analysed)."""

    id: uuid.UUID
    created_at: datetime
    # The report changed since this analysis ran (RP-36's `report_hash`): offer a re-run.
    stale: bool
    overall: OverallSentiment | None = None
    sections: list[SectionSentiment] = Field(default_factory=list)  # in report order
    sources: list[SourceSentiment] = Field(default_factory=list)  # in label order
    recommendations: Recommendations = Field(default_factory=Recommendations)
    missing: list[MissingPart] = Field(default_factory=list)
    # Recommendation items the analysis dropped because they cited an unknown section or source.
    dropped_items: int = 0
