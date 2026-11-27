"""API gateway: the only service exposed to clients.

Responsibilities:

1. Authenticate ``/api/users/*`` requests by introspecting the bearer token with auth, and
   pass the subject to users in ``X-Authenticated-Subject``. The client's ``Authorization``
   header is not forwarded.
2. Forward requests with a bounded timeout and the caller's correlation ID.
3. Translate transport failures into errors a client can act on, without hiding upstream
   answers:

   ======================================  =============================================
   Upstream outcome                        Gateway response
   ======================================  =============================================
   2xx / 4xx                               passed through unchanged (body and status)
   503 (upstream's dependency is down)     passed through unchanged
   other 5xx                               ``502 upstream_error``
   no answer within the timeout            ``504 upstream_timeout``
   connection refused / reset / DNS        ``503 upstream_unavailable``
   ======================================  =============================================
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Path, Request, Response
from pydantic import AnyHttpUrl, Field
from pydantic_settings import SettingsConfigDict

from ifl.common.app import build_app
from ifl.common.correlation import internal_http_client
from ifl.common.errors import ServiceError
from ifl.common.health import CheckResult
from ifl.common.logs import log_event
from ifl.common.settings import BaseServiceSettings

SERVICE = "gateway"
logger = logging.getLogger("ifl.gateway")

_BEARER_CHALLENGE = 'Bearer realm="ifl"'


class Settings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", extra="ignore", frozen=True)

    auth_url: AnyHttpUrl
    users_url: AnyHttpUrl
    # Must be shorter than the deadline clients use, or clients give up first and never see
    # the gateway's 504 (see scenarios/06-timeout-budget).
    upstream_timeout_seconds: float = Field(default=5.0, gt=0, le=120)


def _base(url: AnyHttpUrl) -> str:
    return str(url).rstrip("/")


def _upstream_error_code(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = body["error"].get("code")
        return code if isinstance(code, str) else None
    return None


def create_app(settings: Settings) -> FastAPI:
    timeout = settings.upstream_timeout_seconds
    http = internal_http_client(timeout)
    upstreams = {"auth": _base(settings.auth_url), "users": _base(settings.users_url)}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log_event(logger, "gateway.upstreams", upstream_timeout_s=timeout, upstreams=upstreams)
        try:
            yield
        finally:
            await http.aclose()

    def identity_check(name: str) -> Any:
        """Readiness: the upstream answers *and* is the service we expect at that URL."""

        async def check() -> CheckResult:
            try:
                resp = await http.get(f"{upstreams[name]}/health/live", timeout=1.5)
            except httpx.TimeoutException:
                return CheckResult(False, {"reason": "timeout"})
            except httpx.TransportError as exc:
                return CheckResult(False, {"reason": "unreachable", "exc_type": type(exc).__name__})
            found = None
            with suppress(ValueError, AttributeError):
                found = resp.json().get("service")
            if resp.status_code != 200 or found != name:
                return CheckResult(
                    False,
                    {"reason": "wrong_service", "found": found, "http_status": resp.status_code},
                )
            return CheckResult(True)

        return check

    checks = {name: identity_check(name) for name in upstreams}
    app = build_app(SERVICE, settings, checks, lifespan)

    async def call(
        upstream: str,
        method: str,
        path: str,
        *,
        content: bytes | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
        params: Any = None,
    ) -> httpx.Response:
        url = f"{upstreams[upstream]}{path}"
        try:
            resp = await http.request(
                method, url, content=content, json=json, headers=headers, params=params
            )
        except httpx.TimeoutException as exc:
            log_event(
                logger,
                "gateway.upstream_timeout",
                logging.ERROR,
                upstream=upstream,
                path=path,
                timeout_s=timeout,
                exc_type=type(exc).__name__,
            )
            raise ServiceError(
                504,
                "upstream_timeout",
                f"{upstream} did not respond within {timeout}s",
                [{"upstream": upstream, "timeout_s": timeout}],
            ) from exc
        except httpx.TransportError as exc:
            log_event(
                logger,
                "gateway.upstream_unavailable",
                logging.ERROR,
                upstream=upstream,
                path=path,
                exc_type=type(exc).__name__,
            )
            raise ServiceError(
                503,
                "upstream_unavailable",
                f"{upstream} is unreachable",
                [{"upstream": upstream, "exc_type": type(exc).__name__}],
            ) from exc
        if resp.status_code >= 500 and resp.status_code != 503:
            upstream_code = _upstream_error_code(resp)
            log_event(
                logger,
                "gateway.upstream_error",
                logging.ERROR,
                upstream=upstream,
                path=path,
                upstream_status=resp.status_code,
                upstream_code=upstream_code,
            )
            raise ServiceError(
                502,
                "upstream_error",
                f"{upstream} failed",
                [
                    {
                        "upstream": upstream,
                        "upstream_status": resp.status_code,
                        "upstream_code": upstream_code,
                    }
                ],
            )
        return resp

    def relay(resp: httpx.Response) -> Response:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type"),
        )

    async def authenticate(request: Request) -> str:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise ServiceError(
                401,
                "missing_credentials",
                "A bearer token is required",
                headers={"WWW-Authenticate": _BEARER_CHALLENGE},
            )
        resp = await call("auth", "POST", "/auth/introspect", json={"token": token})
        if resp.status_code == 503:
            raise ServiceError(
                503,
                "dependency_unavailable",
                "Authentication is temporarily unavailable",
                [{"upstream": "auth", "upstream_code": _upstream_error_code(resp)}],
            )
        if resp.status_code != 200:
            raise ServiceError(
                502,
                "upstream_error",
                "Unexpected response from auth",
                [{"upstream": "auth", "upstream_status": resp.status_code}],
            )
        info = resp.json()
        if info.get("active") is True and isinstance(info.get("sub"), str):
            return str(info["sub"])
        expired = info.get("reason") == "token_expired"
        code = "token_expired" if expired else "invalid_token"
        description = "The access token expired" if expired else "The access token is invalid"
        log_event(logger, "gateway.auth_rejected", logging.INFO, reason=code)
        raise ServiceError(
            401,
            code,
            description,
            headers={
                "WWW-Authenticate": (
                    f'{_BEARER_CHALLENGE}, error="invalid_token", error_description="{description}"'
                )
            },
        )

    async def to_users(request: Request, path: str) -> Response:
        subject = await authenticate(request)
        headers = {"X-Authenticated-Subject": subject}
        content_type = request.headers.get("content-type")
        if content_type:
            headers["Content-Type"] = content_type
        resp = await call(
            "users",
            request.method,
            path,
            content=await request.body(),
            headers=headers,
            params=request.query_params,
        )
        return relay(resp)

    async def to_auth(request: Request, path: str) -> Response:
        headers = {"Content-Type": request.headers.get("content-type", "application/json")}
        resp = await call("auth", "POST", path, content=await request.body(), headers=headers)
        return relay(resp)

    @app.post("/api/auth/register")
    async def register(request: Request) -> Response:
        return await to_auth(request, "/auth/register")

    @app.post("/api/auth/token")
    async def token(request: Request) -> Response:
        return await to_auth(request, "/auth/token")

    @app.api_route("/api/users", methods=["GET", "POST"])
    async def users_collection(request: Request) -> Response:
        return await to_users(request, "/users")

    @app.get("/api/users/{user_id}")
    async def users_item(
        request: Request,
        # The id becomes part of the upstream path; dots and other characters that could
        # rewrite that path (``..``) are rejected here. Whether it is a valid UUID is the
        # users service's decision.
        user_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$")],
    ) -> Response:
        return await to_users(request, f"/users/{user_id}")

    return app
