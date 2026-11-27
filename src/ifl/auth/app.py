"""Auth service.

- ``POST /auth/register``: create credentials.
- ``POST /auth/token``: exchange username and password for an opaque bearer token.
- ``POST /auth/introspect``: internal; tell a caller whether a token is active and, if not,
  why (``token_expired`` or ``token_unknown``). The gateway calls this on every request.

Expiry is computed and compared with the database clock (``now()``), so clock drift between
auth replicas cannot change a token's lifetime.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

import psycopg
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from pydantic_settings import SettingsConfigDict

from ifl.auth.passwords import DUMMY_HASH, hash_password, verify_password
from ifl.common.app import build_app
from ifl.common.db import Database
from ifl.common.errors import ServiceError
from ifl.common.logs import log_event
from ifl.common.settings import BaseServiceSettings

SERVICE = "auth"
logger = logging.getLogger("ifl.auth")


class Settings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="AUTH_", extra="ignore", frozen=True)

    database_url: SecretStr
    # HMAC key for stored token hashes. Rotating it invalidates every issued token.
    token_pepper: SecretStr = Field(min_length=16)
    token_ttl_seconds: int = Field(default=900, ge=1, le=86_400)


Username = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_.-]{3,64}$")]


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Username
    password: str = Field(min_length=12, max_length=128)


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_in: int
    expires_at: datetime


class IntrospectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=256)


class IntrospectResponse(BaseModel):
    active: bool
    sub: str | None = None
    expires_at: datetime | None = None
    reason: Literal["token_expired", "token_unknown"] | None = None


def create_app(settings: Settings) -> FastAPI:
    db = Database(settings.database_url.get_secret_value(), SERVICE, "ifl.auth.migrations")
    pepper = settings.token_pepper.get_secret_value().encode()

    def token_hash(token: str) -> str:
        return hmac.new(pepper, token.encode(), hashlib.sha256).hexdigest()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await db.start()
        try:
            yield
        finally:
            await db.stop()

    app = build_app(SERVICE, settings, {"database": db.check}, lifespan)

    @app.post("/auth/register", status_code=201)
    async def register(body: RegisterRequest) -> dict[str, str]:
        password_hash = await asyncio.to_thread(hash_password, body.password)
        try:
            async with db.connection() as conn:
                await conn.execute(
                    "INSERT INTO credentials (username, password_hash) VALUES (%s, %s)",
                    (body.username, password_hash),
                )
        except psycopg.errors.UniqueViolation:
            raise ServiceError(409, "username_taken", "Username is already registered") from None
        log_event(logger, "auth.registered", username=body.username)
        return {"username": body.username}

    @app.post("/auth/token")
    async def issue_token(body: TokenRequest) -> TokenResponse:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT password_hash FROM credentials WHERE username = %s", (body.username,)
            )
            row = await cur.fetchone()
        stored = row[0] if row else DUMMY_HASH
        valid = await asyncio.to_thread(verify_password, body.password, stored)
        if row is None or not valid:
            log_event(logger, "auth.login_failed", logging.WARNING, username=body.username)
            raise ServiceError(401, "invalid_credentials", "Invalid username or password")

        token = secrets.token_urlsafe(32)
        async with db.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO tokens (token_hash, username, expires_at)"
                " VALUES (%s, %s, now() + make_interval(secs => %s))"
                " RETURNING expires_at",
                (token_hash(token), body.username, settings.token_ttl_seconds),
            )
            issued = await cur.fetchone()
        assert issued is not None
        log_event(logger, "auth.token_issued", username=body.username, expires_at=issued[0])
        return TokenResponse(
            access_token=token, expires_in=settings.token_ttl_seconds, expires_at=issued[0]
        )

    @app.post("/auth/introspect")
    async def introspect(body: IntrospectRequest) -> IntrospectResponse:
        async with db.connection() as conn:
            cur = await conn.execute(
                "SELECT username, expires_at, expires_at > now() FROM tokens WHERE token_hash = %s",
                (token_hash(body.token),),
            )
            row = await cur.fetchone()
        if row is None:
            log_event(logger, "auth.token_rejected", reason="token_unknown")
            return IntrospectResponse(active=False, reason="token_unknown")
        username, expires_at, active = row
        if not active:
            log_event(
                logger,
                "auth.token_rejected",
                reason="token_expired",
                username=username,
                expired_at=expires_at,
            )
            return IntrospectResponse(active=False, reason="token_expired", expires_at=expires_at)
        return IntrospectResponse(active=True, sub=username, expires_at=expires_at)

    return app
