"""Request and response bodies of the chat API (RP-42).

Shapes follow what the web already reads (`web/src/api/chat.ts`, RP-43). The SSE event payloads
are here too, so the route builds them from one definition, but OpenAPI only documents the
stream's envelope: the web keeps hand-written types for them (as for the progress stream).
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

QUESTION_MAX_CHARS = 2000

QuestionText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=QUESTION_MAX_CHARS)
]


class ChatCitation(BaseModel):
    """One citation of an answer: the report section the passage came from and the fetched
    source it cites (a stable `S` label and its URL)."""

    section_id: str
    section_title: str
    source_label: str
    source_url: str


class ChatSession(BaseModel):
    """`POST /api/reports/{id}/chats` → 201."""

    id: uuid.UUID
    report_id: uuid.UUID
    created_at: datetime


class ChatMessage(BaseModel):
    """One item of `GET /api/chats/{cid}/messages`, oldest first."""

    id: uuid.UUID
    role: Literal["user", "assistant"]
    # Markdown, untrusted LLM output: the web renders it without raw HTML, links or images.
    content: str
    # Empty for questions and not-found answers.
    citations: list[ChatCitation]
    # True for an assistant message that is the "not in the report" answer.
    not_found: bool
    created_at: datetime


class AskBody(BaseModel):
    """`POST /api/chats/{cid}/messages`"""

    model_config = ConfigDict(extra="forbid")

    content: QuestionText


# ---------------------------------------------------------------- SSE event payloads


class TokenEvent(BaseModel):
    """`token`: the next piece of the answer's text."""

    text: str


class CitationsEvent(BaseModel):
    """`citations`: the last event of an answer. `message_id` is the stored answer's id."""

    message_id: uuid.UUID
    citations: list[ChatCitation]
    not_found: bool


class FailureEvent(BaseModel):
    """`failure`: the answer could not be completed (instead of `citations`)."""

    error: str
    request_id: str | None
