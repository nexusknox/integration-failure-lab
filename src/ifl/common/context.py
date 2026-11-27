"""Request-scoped context shared by logging, error handling and outbound HTTP calls."""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar, Token

CORRELATION_HEADER = "X-Correlation-ID"

# Accept caller-supplied IDs only if they are short and made of safe characters. Anything else
# (newlines, quotes, very long values) is replaced, so a client cannot inject content into logs
# or downstream headers through this field.
_VALID_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def is_valid_correlation_id(value: str) -> bool:
    return bool(_VALID_CORRELATION_ID.fullmatch(value))


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def get_correlation_id() -> str | None:
    return _correlation_id.get()


def set_correlation_id(value: str | None) -> Token[str | None]:
    return _correlation_id.set(value)


def reset_correlation_id(token: Token[str | None]) -> None:
    _correlation_id.reset(token)
