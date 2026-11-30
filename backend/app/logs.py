"""JSON logs with a request id (RP-22).

Every log record gets a `request_id` attribute when it is created: the id of the HTTP request
being handled (set by the API's request middleware), or None outside a request. Records are
written to stdout as one JSON object per line.

Log ids, never emails, tokens or URLs with credentials (security rules: no PII in logs).
"""

import json
import logging
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Attributes every LogRecord has; anything else on a record came from `extra=` and is logged
# (except uvicorn's ANSI-coloured duplicate of the message).
_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "taskName",
    "color_message",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None),
        }
        entry |= {k: v for k, v in vars(record).items() if k not in _STANDARD_ATTRS}
        if record.exc_info:
            # Server-side only: tracebacks go to the log, never to the client.
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def _install_record_factory() -> None:
    old_factory = logging.getLogRecordFactory()
    if getattr(old_factory, "_adds_request_id", False):
        return

    def factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = old_factory(*args, **kwargs)
        record.request_id = request_id_var.get()
        return record

    factory._adds_request_id = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


def configure_logging(level: int = logging.INFO) -> None:
    """Send all logs, uvicorn's included, to stdout as JSON. Safe to call more than once."""
    _install_record_factory()
    root = logging.getLogger()
    # Replace only a handler installed by an earlier call; leave others (e.g. pytest's) alone.
    for old in [h for h in root.handlers if getattr(h, "_json_stdout", False)]:
        root.removeHandler(old)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler._json_stdout = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    # The request middleware writes its own access line, with the request id.
    logging.getLogger("uvicorn.access").disabled = True


def log_error_type(
    logger: logging.Logger, text: str, exc: BaseException, *, extra: dict[str, Any] | None = None
) -> None:
    """Log an error as `text (ExceptionType)` with the frames it was raised from, but never the
    exception's message: a validation or provider error can quote the user's own input (a
    question, feedback, an outline edit), which must not reach the logs (Contract 6)."""
    frames = traceback.format_list(traceback.extract_tb(exc.__traceback__))
    logger.error(
        "%s (%s)", text, type(exc).__name__, extra={**(extra or {}), "trace": "".join(frames)}
    )
