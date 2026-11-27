"""JSON-lines structured logging.

Every record is one JSON object on stdout with a stable set of keys (``ts``, ``level``,
``service``, ``logger``, ``event``, ``correlation_id``) plus event-specific fields passed via
:func:`log_event`. Field names that look sensitive are redacted as a last line of defence; code
should still never pass secrets to the logger in the first place.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ifl.common.context import get_correlation_id

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"(passw(or)?d|secret|token|authorization|pepper|api[_-]?key|cookie|credential)",
    re.IGNORECASE,
)


def redact(value: Any) -> Any:
    """Return a copy of ``value`` with sensitive-looking mapping keys replaced."""
    if isinstance(value, Mapping):
        return {
            str(k): (REDACTED if _SENSITIVE_KEY.search(str(k)) else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return value


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": self.service,
            "logger": record.name,
            "event": record.getMessage(),
        }
        correlation_id = get_correlation_id()
        if correlation_id is not None:
            payload["correlation_id"] = correlation_id
        fields = getattr(record, "fields", None)
        if isinstance(fields, Mapping):
            for key, value in redact(fields).items():
                # Event fields must not overwrite the envelope keys above.
                payload.setdefault(key, value)
        if record.exc_info:
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=_json_default, ensure_ascii=False)


def configure_logging(service: str, level: str = "INFO") -> None:
    """Route the root logger and uvicorn's loggers through one JSON handler on stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error"):
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
    # Access logging is done by CorrelationIdMiddleware so that it carries the correlation ID.
    logging.getLogger("uvicorn.access").disabled = True
    # httpx logs every request at INFO; our own events already record upstream calls with
    # more context, so keep only its warnings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def log_event(
    logger: logging.Logger,
    event: str,
    level: int = logging.INFO,
    exc_info: bool = False,
    **fields: Any,
) -> None:
    logger.log(level, event, extra={"fields": fields}, exc_info=exc_info)
