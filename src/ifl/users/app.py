"""Users service.

Reached only through the gateway, which authenticates the caller and passes the subject in
``X-Authenticated-Subject``. The service trusts that header because it is not exposed outside
the internal network (documented limitation in ADR-0001).

After a user is committed, a ``user.created`` event is posted to the webhooks service. This is
best effort: if webhooks is down the event is lost and ``event.publish_failed`` is logged. The
transactional-outbox fix is listed as future work in ADR-0001.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, Query
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, EmailStr, Field, SecretStr
from pydantic_settings import SettingsConfigDict

from ifl.common.app import build_app
from ifl.common.correlation import internal_http_client
from ifl.common.db import Database
from ifl.common.errors import ServiceError
from ifl.common.logs import log_event
from ifl.common.settings import BaseServiceSettings

SERVICE = "users"
logger = logging.getLogger("ifl.users")


class Settings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="USERS_", extra="ignore", frozen=True)

    database_url: SecretStr
    # Where user.created events go. Unset disables publishing (logged at startup).
    webhooks_url: AnyHttpUrl | None = None
    webhooks_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    # FAULT INJECTION, for the timeout scenario only: delay every /users request. Never set
    # this outside the lab.
    fault_latency_ms: int = Field(default=0, ge=0, le=60_000)


class UserCreate(BaseModel):
    """v2 payload. v1 clients sent ``name``; ``extra="forbid"`` makes that a clear 422."""

    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=200)


class User(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    created_by: str
    created_at: datetime


def _user(row: tuple[Any, ...]) -> User:
    return User(id=row[0], email=row[1], full_name=row[2], created_by=row[3], created_at=row[4])


async def require_subject(
    x_authenticated_subject: Annotated[str | None, Header()] = None,
) -> str:
    if not x_authenticated_subject:
        raise ServiceError(
            401, "missing_subject", "Requests must come through the gateway with a subject"
        )
    return x_authenticated_subject


def create_app(settings: Settings) -> FastAPI:
    db = Database(settings.database_url.get_secret_value(), SERVICE, "ifl.users.migrations")
    http = internal_http_client(settings.webhooks_timeout_seconds)
    events_url = (
        f"{str(settings.webhooks_url).rstrip('/')}/events" if settings.webhooks_url else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.fault_latency_ms:
            log_event(
                logger,
                "fault_injection.enabled",
                logging.WARNING,
                fault="latency",
                latency_ms=settings.fault_latency_ms,
            )
        if events_url is None:
            log_event(logger, "events.disabled", logging.WARNING, reason="USERS_WEBHOOKS_URL unset")
        await db.start()
        try:
            yield
        finally:
            await db.stop()
            await http.aclose()

    app = build_app(SERVICE, settings, {"database": db.check}, lifespan)

    async def injected_latency() -> None:
        if settings.fault_latency_ms:
            await asyncio.sleep(settings.fault_latency_ms / 1000)

    async def publish(event_type: str, data: dict[str, Any]) -> None:
        if events_url is None:
            return
        try:
            resp = await http.post(events_url, json={"type": event_type, "data": data})
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log_event(
                logger,
                "event.publish_failed",
                logging.ERROR,
                event_type=event_type,
                exc_type=type(exc).__name__,
                upstream_status=status,
            )
            return
        log_event(logger, "event.published", event_type=event_type)

    guarded = [Depends(injected_latency)]

    @app.post("/users", status_code=201, dependencies=guarded)
    async def create_user(body: UserCreate, subject: str = Depends(require_subject)) -> User:
        try:
            async with db.connection() as conn:
                cur = await conn.execute(
                    "INSERT INTO users (email, full_name, created_by) VALUES (%s, %s, %s)"
                    " RETURNING id, email, full_name, created_by, created_at",
                    (body.email, body.full_name, subject),
                )
                row = await cur.fetchone()
        except psycopg.errors.UniqueViolation:
            raise ServiceError(
                409, "email_taken", "A user with this email already exists"
            ) from None
        assert row is not None
        user = _user(row)
        log_event(logger, "user.created", user_id=str(user.id), created_by=subject)
        await publish("user.created", user.model_dump(mode="json"))
        return user

    @app.get("/users/{user_id}", dependencies=guarded)
    async def get_user(user_id: uuid.UUID, _: str = Depends(require_subject)) -> User:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT id, email, full_name, created_by, created_at FROM users WHERE id = %s",
                (user_id,),
            )
            row = await cur.fetchone()
        if row is None:
            raise ServiceError(404, "user_not_found", "No user with this id")
        return _user(row)

    @app.get("/users", dependencies=guarded)
    async def list_users(
        _: str = Depends(require_subject),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, list[User]]:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT id, email, full_name, created_by, created_at FROM users"
                " ORDER BY created_at DESC LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        return {"items": [_user(r) for r in rows]}

    return app
