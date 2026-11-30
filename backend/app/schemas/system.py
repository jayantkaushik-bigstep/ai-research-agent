"""Schemas for the app shell: health, readiness and the error body (RP-22)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

CheckStatus = Literal["ok", "unavailable"]


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class Readiness(BaseModel):
    status: CheckStatus
    database: CheckStatus
    redis: CheckStatus


class ErrorBody(BaseModel):
    """Every error response. Never carries a stack trace; `request_id` matches the logs."""

    error: str
    request_id: str | None


class QuotaErrorBody(ErrorBody):
    """429 body when a quota is used up (RP-18). `reset_at` is when the limit starts over, or
    null when it never does (e.g. the feedback limit of one report)."""

    reset_at: datetime | None
