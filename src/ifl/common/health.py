"""Liveness, readiness and safe configuration inspection.

- ``GET /health/live``: the process is up and serving HTTP. Never touches dependencies, so an
  orchestrator does not restart a healthy process because the database is down.
- ``GET /health/ready``: every dependency check passed within its timeout. Returns 503 with a
  per-check breakdown otherwise.
- ``GET /diagnostics/config``: redacted settings plus runtime facts, behind
  ``X-Diagnostics-Token``. Disabled (404) unless the service has a diagnostics token configured.

Readiness output is unauthenticated, so checks report short classified reasons (for example
``connection_refused``) rather than raw exception text, which can contain hostnames or users.
"""

from __future__ import annotations

import asyncio
import hmac
import platform
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from ifl import __version__
from ifl.common.errors import ServiceError
from ifl.common.settings import BaseServiceSettings, redacted_config


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    detail: dict[str, Any] = field(default_factory=dict)


Check = Callable[[], Awaitable[CheckResult]]


async def run_check(check: Check, limit_s: float) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        async with asyncio.timeout(limit_s):
            result = await check()
    except TimeoutError:
        return {"status": "error", "reason": "timeout", "timeout_s": limit_s}
    except Exception as exc:  # a failing check must not fail the endpoint
        return {"status": "error", "reason": "check_crashed", "exc_type": type(exc).__name__}
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    return {"status": "ok" if result.ok else "error", "latency_ms": elapsed, **result.detail}


def health_router(
    service: str,
    settings: BaseServiceSettings,
    checks: dict[str, Check],
    check_timeout: float = 2.0,
    runtime_info: Callable[[], dict[str, Any]] | None = None,
) -> APIRouter:
    router = APIRouter()
    started_at = time.time()

    @router.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok", "service": service, "version": __version__}

    @router.get("/health/ready")
    async def ready() -> JSONResponse:
        names = list(checks)
        results = await asyncio.gather(*(run_check(checks[n], check_timeout) for n in names))
        report = dict(zip(names, results, strict=True))
        all_ok = all(r["status"] == "ok" for r in results)
        return JSONResponse(
            status_code=200 if all_ok else 503,
            content={
                "status": "ready" if all_ok else "not_ready",
                "service": service,
                "checks": report,
            },
        )

    @router.get("/diagnostics/config")
    async def diagnostics(
        x_diagnostics_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        expected = settings.diagnostics_token
        if expected is None:
            raise ServiceError(404, "not_found", "Diagnostics are disabled")
        if x_diagnostics_token is None or not hmac.compare_digest(
            x_diagnostics_token.encode(), expected.get_secret_value().encode()
        ):
            raise ServiceError(403, "forbidden", "Invalid diagnostics token")
        return {
            "service": service,
            "version": __version__,
            "python": platform.python_version(),
            "uptime_s": round(time.time() - started_at, 1),
            "config": redacted_config(settings),
            "runtime": runtime_info() if runtime_info else {},
        }

    return router
