"""Assemble a service: FastAPI app with shared middleware, error handling and health routes."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, TypeVar

from fastapi import FastAPI

from ifl import __version__
from ifl.common.correlation import CorrelationIdMiddleware
from ifl.common.errors import install_error_handlers
from ifl.common.health import Check, health_router
from ifl.common.settings import EX_CONFIG, BaseServiceSettings, ConfigError, load_settings

S = TypeVar("S", bound=BaseServiceSettings)

Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def build_app(
    service: str,
    settings: BaseServiceSettings,
    checks: dict[str, Check],
    lifespan: Lifespan | None = None,
    runtime_info: Callable[[], dict[str, Any]] | None = None,
) -> FastAPI:
    app = FastAPI(title=f"ifl-{service}", version=__version__, lifespan=lifespan)
    install_error_handlers(app)
    app.add_middleware(CorrelationIdMiddleware)
    app.include_router(health_router(service, settings, checks, runtime_info=runtime_info))
    return app


def load_settings_or_exit(settings_cls: type[S], service: str) -> S:
    """Fail fast: print one structured error line to stderr and exit 78 on bad configuration.

    Logging is not configured yet at this point (the log level is itself a setting), so the
    line is written directly in the same JSON shape the formatter uses.
    """
    try:
        return load_settings(settings_cls, service)
    except ConfigError as exc:
        line = {
            "ts": datetime.now(tz=UTC).isoformat(timespec="milliseconds"),
            "level": "critical",
            "service": service,
            "logger": "ifl.startup",
            "event": "config.invalid",
            "problems": exc.problems,
            "exit_code": EX_CONFIG,
        }
        print(json.dumps(line), file=sys.stderr, flush=True)
        raise SystemExit(EX_CONFIG) from None
