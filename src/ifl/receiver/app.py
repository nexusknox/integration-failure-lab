"""Receiver: stands in for a third-party system that consumes our webhooks.

It is a real HTTP consumer, not a stub: it verifies signatures, counts requests and records
what it processed. Its failure behaviour comes from configuration so the retry scenario can
reproduce specific downstream conditions:

- ``RECEIVER_FAIL_FIRST_N`` / ``RECEIVER_FAIL_STATUS`` / ``RECEIVER_RETRY_AFTER_SECONDS``: the
  first N authentic requests fail with that status (optionally with ``Retry-After``).
- ``RECEIVER_PROCESS_DELAY_MS``: the event is processed, then the response is delayed. If the
  delay exceeds the sender's timeout, the sender retries something already processed, which
  is the classic way at-least-once delivery creates duplicates.
- ``RECEIVER_IDEMPOTENT``: ``false`` models a naive consumer that processes every request;
  ``true`` (the reference fix) de-duplicates on ``Webhook-Id``.

State is in memory: one process models one consumer for one test. A real consumer would
de-duplicate with a durable unique constraint.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict

from ifl.common.app import build_app
from ifl.common.context import get_correlation_id
from ifl.common.errors import error_response
from ifl.common.health import CheckResult
from ifl.common.logs import log_event
from ifl.common.settings import BaseServiceSettings
from ifl.common.webhook_signature import ID_HEADER, verify

SERVICE = "receiver"
logger = logging.getLogger("ifl.receiver")


class Settings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="RECEIVER_", extra="ignore", frozen=True)

    signing_secret: SecretStr = Field(min_length=16)
    fail_first_n: int = Field(default=0, ge=0)
    fail_status: int = Field(default=500, ge=400, le=599)
    retry_after_seconds: int | None = Field(default=None, ge=0, le=3600)
    process_delay_ms: int = Field(default=0, ge=0, le=60_000)
    idempotent: bool = True


def create_app(settings: Settings) -> FastAPI:
    secret = settings.signing_secret.get_secret_value()
    state: dict[str, Any] = {"requests": 0, "processed": [], "seen": set()}

    async def always_ok() -> CheckResult:
        return CheckResult(True)

    app = build_app(SERVICE, settings, {"self": always_ok})

    @app.post("/webhooks")
    async def receive(request: Request) -> JSONResponse:
        body = await request.body()
        problem = verify(secret, request.headers, body)
        if problem is not None:
            log_event(logger, "webhook.rejected", logging.WARNING, reason=problem)
            return error_response(401, "invalid_signature", f"Signature check failed: {problem}")

        webhook_id = request.headers[ID_HEADER]
        state["requests"] += 1
        attempt_seen = state["requests"]
        if attempt_seen <= settings.fail_first_n:
            log_event(
                logger,
                "webhook.simulated_failure",
                logging.WARNING,
                webhook_id=webhook_id,
                status=settings.fail_status,
                request_number=attempt_seen,
            )
            headers = (
                {"Retry-After": str(settings.retry_after_seconds)}
                if settings.retry_after_seconds is not None
                else None
            )
            return error_response(
                settings.fail_status, "simulated_failure", "Configured failure", headers=headers
            )

        # Check-and-record has no await in between, so it is atomic on the event loop.
        if settings.idempotent and webhook_id in state["seen"]:
            log_event(logger, "webhook.duplicate_ignored", webhook_id=webhook_id)
            return JSONResponse({"status": "duplicate"})
        state["seen"].add(webhook_id)
        event = json.loads(body)
        state["processed"].append(
            {
                "webhook_id": webhook_id,
                "event_id": event.get("id"),
                "type": event.get("type"),
                "data": event.get("data"),
                "correlation_id": get_correlation_id(),
                "processed_at": datetime.now(tz=UTC).isoformat(),
            }
        )
        log_event(logger, "webhook.processed", webhook_id=webhook_id, type=event.get("type"))
        if settings.process_delay_ms:
            await asyncio.sleep(settings.process_delay_ms / 1000)
        return JSONResponse({"status": "processed"})

    @app.get("/webhooks/received")
    async def received() -> dict[str, Any]:
        return {"requests": state["requests"], "processed": state["processed"]}

    return app
