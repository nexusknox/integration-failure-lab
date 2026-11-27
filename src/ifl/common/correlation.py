"""Correlation ID propagation for inbound requests and outbound HTTP calls.

``CorrelationIdMiddleware`` is a plain ASGI middleware rather than a ``BaseHTTPMiddleware`` so
the context variable it sets is visible to the endpoint and to everything the endpoint awaits.
It also writes the access log line and acts as the last-resort handler for unhandled
exceptions, so even a crash returns the error envelope with the correlation ID.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ifl.common.context import (
    CORRELATION_HEADER,
    get_correlation_id,
    is_valid_correlation_id,
    new_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from ifl.common.errors import error_response
from ifl.common.logs import log_event

access_logger = logging.getLogger("ifl.access")
error_logger = logging.getLogger("ifl.errors")

_QUIET_PATH_PREFIXES = ("/health/",)


class CorrelationIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(CORRELATION_HEADER)
        accepted = incoming is not None and is_valid_correlation_id(incoming)
        correlation_id = incoming if accepted and incoming is not None else new_correlation_id()
        token = set_correlation_id(correlation_id)

        status_code = 500
        response_started = False
        started = time.perf_counter()

        async def send_with_header(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[CORRELATION_HEADER] = correlation_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        except Exception:
            log_event(
                error_logger,
                "http.unhandled_exception",
                logging.ERROR,
                exc_info=True,
                method=scope.get("method"),
                path=scope.get("path"),
            )
            if not response_started:
                response = error_response(500, "internal_error", "Internal server error")
                await response(scope, receive, send_with_header)
        finally:
            path = scope.get("path", "")
            quiet = path.startswith(_QUIET_PATH_PREFIXES) and status_code < 400
            fields: dict[str, Any] = {
                "method": scope.get("method"),
                "path": path,
                "status": status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            if incoming is not None and not accepted:
                fields["correlation_id_rejected"] = True
            log_event(
                access_logger, "http.request", logging.DEBUG if quiet else logging.INFO, **fields
            )
            reset_correlation_id(token)


async def propagate_correlation_id(request: httpx.Request) -> None:
    """httpx request hook: forward the current correlation ID unless one is already set."""
    correlation_id = get_correlation_id()
    if correlation_id is not None and CORRELATION_HEADER not in request.headers:
        request.headers[CORRELATION_HEADER] = correlation_id


def internal_http_client(timeout: float) -> httpx.AsyncClient:
    """HTTP client for service-to-service calls.

    ``trust_env=False`` keeps proxy environment variables from rerouting internal traffic.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [propagate_correlation_id]},
    )
