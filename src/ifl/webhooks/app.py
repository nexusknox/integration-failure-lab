"""Webhooks service API.

- ``POST /subscriptions``: register a URL for event types (``"*"`` matches all).
- ``POST /events``: fan an event out into one delivery per matching subscription. An optional
  ``id`` makes publishing idempotent: re-posting the same event creates no new deliveries.
- ``GET /deliveries`` and ``GET /deliveries/{id}``: delivery state and per-attempt history.
- ``POST /deliveries/{id}/redrive``: send a dead delivery once more after the consumer is
  fixed. If that attempt fails, the delivery returns to ``dead``.

These endpoints are internal (see ADR-0001). Subscription URLs must be http(s); there is no
SSRF allow-list, which would be required before accepting URLs from untrusted tenants.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal, Self

import httpx
from fastapi import FastAPI, Query
from psycopg.types.json import Jsonb
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic import StringConstraints as Str
from pydantic_settings import SettingsConfigDict

from ifl.common.app import build_app
from ifl.common.context import get_correlation_id
from ifl.common.correlation import propagate_correlation_id
from ifl.common.db import Database
from ifl.common.errors import ServiceError
from ifl.common.logs import log_event
from ifl.common.settings import BaseServiceSettings
from ifl.webhooks.worker import DeliveryWorker

SERVICE = "webhooks"
logger = logging.getLogger("ifl.webhooks")

EventType = Annotated[str, Str(pattern=r"^(\*|[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+)$")]


class Settings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="WEBHOOKS_", extra="ignore", frozen=True)

    database_url: SecretStr
    signing_secret: SecretStr = Field(min_length=16)
    max_attempts: int = Field(default=5, ge=1, le=20)
    backoff_base_seconds: float = Field(default=1.0, gt=0)
    backoff_max_seconds: float = Field(default=60.0, gt=0)
    delivery_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    lease_seconds: float = Field(default=30.0, gt=0)
    poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    batch_size: int = Field(default=10, ge=1, le=100)

    @model_validator(mode="after")
    def lease_outlives_delivery(self) -> Self:
        # If the lease could expire mid-request, a second worker would send the same delivery
        # concurrently. Reject that configuration at startup.
        if self.lease_seconds <= self.delivery_timeout_seconds:
            raise ValueError("WEBHOOKS_LEASE_SECONDS must exceed WEBHOOKS_DELIVERY_TIMEOUT_SECONDS")
        if self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError(
                "WEBHOOKS_BACKOFF_MAX_SECONDS must be >= WEBHOOKS_BACKOFF_BASE_SECONDS"
            )
        return self


class SubscriptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: AnyHttpUrl
    event_types: list[EventType] = Field(min_length=1, max_length=20)


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: uuid.UUID | None = None
    type: EventType
    data: dict[str, Any]


class Attempt(BaseModel):
    attempt: int
    started_at: datetime
    duration_ms: int
    status_code: int | None
    error: str | None
    outcome: Literal["success", "retry", "dead"]


class Delivery(BaseModel):
    id: uuid.UUID
    subscription_id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    status: Literal["pending", "in_progress", "succeeded", "dead"]
    attempts: int
    next_attempt_at: datetime
    last_status_code: int | None
    last_error: str | None
    correlation_id: str | None
    history: list[Attempt] | None = None


_DELIVERY_COLUMNS = (
    "id, subscription_id, event_id, event_type, status, attempts, next_attempt_at,"
    " last_status_code, last_error, correlation_id"
)
_DELIVERY_FIELDS = [c.strip() for c in _DELIVERY_COLUMNS.split(",")]


def _delivery(row: tuple[Any, ...]) -> Delivery:
    return Delivery(**dict(zip(_DELIVERY_FIELDS, row, strict=True)))


def create_app(settings: Settings) -> FastAPI:
    db = Database(settings.database_url.get_secret_value(), SERVICE, "ifl.webhooks.migrations")
    # Outbound calls go to subscriber URLs: ignore proxy env, never follow redirects (a
    # redirect could point anywhere), forward the correlation ID the worker sets per delivery.
    http = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.delivery_timeout_seconds),
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [propagate_correlation_id]},
    )
    worker = DeliveryWorker(
        db,
        http,
        signing_secret=settings.signing_secret.get_secret_value(),
        max_attempts=settings.max_attempts,
        backoff_base_s=settings.backoff_base_seconds,
        backoff_max_s=settings.backoff_max_seconds,
        lease_s=settings.lease_seconds,
        poll_interval_s=settings.poll_interval_seconds,
        batch_size=settings.batch_size,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await db.start()
        worker.start()
        try:
            yield
        finally:
            await worker.stop()
            await db.stop()
            await http.aclose()

    app = build_app(SERVICE, settings, {"database": db.check, "worker": worker.check}, lifespan)

    @app.post("/subscriptions", status_code=201)
    async def create_subscription(body: SubscriptionCreate) -> dict[str, Any]:
        async with db.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO subscriptions (url, event_types) VALUES (%s, %s) RETURNING id",
                (str(body.url), body.event_types),
            )
            row = await cur.fetchone()
        assert row is not None
        log_event(logger, "subscription.created", subscription_id=str(row[0]))
        return {"id": row[0], "url": str(body.url), "event_types": body.event_types}

    @app.post("/events", status_code=202)
    async def publish(body: EventIn) -> dict[str, Any]:
        event_id = body.id or uuid.uuid4()
        async with db.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO deliveries"
                " (subscription_id, event_id, event_type, payload, correlation_id)"
                " SELECT id, %s, %s, %s, %s FROM subscriptions"
                " WHERE %s = ANY(event_types) OR '*' = ANY(event_types)"
                " ON CONFLICT (subscription_id, event_id) DO NOTHING",
                (event_id, body.type, Jsonb(body.data), get_correlation_id(), body.type),
            )
            created = cur.rowcount
        log_event(
            logger, "event.accepted", event_id=str(event_id), type=body.type, deliveries=created
        )
        return {"event_id": event_id, "deliveries_created": created}

    @app.get("/deliveries")
    async def list_deliveries(
        status: Literal["pending", "in_progress", "succeeded", "dead"] | None = None,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, list[Delivery]]:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT id, subscription_id, event_id, event_type, status, attempts,"
                " next_attempt_at, last_status_code, last_error, correlation_id"
                " FROM deliveries WHERE (%s::text IS NULL OR status = %s)"
                " ORDER BY created_at DESC LIMIT %s",
                (status, status, limit),
            )
            rows = await cur.fetchall()
        return {"items": [_delivery(r) for r in rows]}

    @app.get("/deliveries/{delivery_id}")
    async def get_delivery(delivery_id: uuid.UUID) -> Delivery:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT id, subscription_id, event_id, event_type, status, attempts,"
                " next_attempt_at, last_status_code, last_error, correlation_id"
                " FROM deliveries WHERE id = %s",
                (delivery_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise ServiceError(404, "delivery_not_found", "No delivery with this id")
            cur = await conn.execute(
                "SELECT attempt, started_at, duration_ms, status_code, error, outcome"
                " FROM delivery_attempts WHERE delivery_id = %s ORDER BY attempt",
                (delivery_id,),
            )
            attempts = await cur.fetchall()
        delivery = _delivery(row)
        delivery.history = [
            Attempt(
                attempt=a[0],
                started_at=a[1],
                duration_ms=a[2],
                status_code=a[3],
                error=a[4],
                outcome=a[5],
            )
            for a in attempts
        ]
        return delivery

    @app.post("/deliveries/{delivery_id}/redrive")
    async def redrive(delivery_id: uuid.UUID) -> dict[str, Any]:
        # One more attempt: the counter is not reset, so the attempt is numbered after the
        # existing history and, if it fails, the delivery goes straight back to dead. An
        # operator redrives after fixing the consumer, not to restart a retry cycle.
        async with db.connection() as conn:
            cur = await conn.execute(
                "UPDATE deliveries SET status = 'pending', next_attempt_at = now(),"
                " updated_at = now()"
                " WHERE id = %s AND status = 'dead' RETURNING id",
                (delivery_id,),
            )
            row = await cur.fetchone()
        if row is None:
            raise ServiceError(
                409, "not_dead", "Only dead deliveries can be redriven (or id is unknown)"
            )
        log_event(logger, "webhook.redriven", delivery_id=str(delivery_id))
        return {"id": delivery_id, "status": "pending"}

    return app
