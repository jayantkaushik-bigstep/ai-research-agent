"""Schemas for the app shell: health, readiness and the error body (RP-22)."""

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
