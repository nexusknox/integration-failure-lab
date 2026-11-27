"""Start a set of services wired to each other, each with its own fresh database.

``overrides`` changes a service's environment before it starts; a value of ``None`` removes
the variable, which is how the missing-configuration scenario takes a variable away.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP, ServiceProcess

AUTH_PEPPER = "stack-auth-pepper-0123456789"
SIGNING_SECRET = "stack-webhook-signing-secret-0123"
DIAGNOSTICS_TOKEN = "stack-diagnostics-token"

# Start order: dependencies first, gateway last.
ORDER = ("auth", "receiver", "webhooks", "users", "gateway")
_DATABASES = {"auth", "users", "webhooks"}


class Stack:
    def __init__(
        self,
        postgres: PostgresCluster,
        log_dir: Path,
        services: Iterable[str] = ("auth", "users", "gateway"),
        overrides: Mapping[str, Mapping[str, str | None]] | None = None,
    ) -> None:
        self.postgres = postgres
        self.log_dir = log_dir
        self.names = [n for n in ORDER if n in set(services)]
        self.overrides = overrides or {}
        self.processes: dict[str, ServiceProcess] = {
            name: ServiceProcess(name, {}, log_dir) for name in self.names
        }
        self.database_urls: dict[str, str] = {}

    def __getitem__(self, name: str) -> ServiceProcess:
        return self.processes[name]

    def _env(self, name: str) -> dict[str, str]:
        p = self.processes
        prefix = name.upper()
        env: dict[str, str] = {f"{prefix}_DIAGNOSTICS_TOKEN": DIAGNOSTICS_TOKEN}
        if name in _DATABASES:
            env[f"{prefix}_DATABASE_URL"] = self.database_urls[name]
        if name == "auth":
            env["AUTH_TOKEN_PEPPER"] = AUTH_PEPPER
        elif name == "users":
            if "webhooks" in p:
                env["USERS_WEBHOOKS_URL"] = p["webhooks"].url
        elif name == "webhooks":
            env.update(
                {
                    "WEBHOOKS_SIGNING_SECRET": SIGNING_SECRET,
                    "WEBHOOKS_POLL_INTERVAL_SECONDS": "0.1",
                    "WEBHOOKS_BACKOFF_BASE_SECONDS": "0.2",
                    "WEBHOOKS_BACKOFF_MAX_SECONDS": "1.0",
                    "WEBHOOKS_DELIVERY_TIMEOUT_SECONDS": "1.0",
                }
            )
        elif name == "receiver":
            env["RECEIVER_SIGNING_SECRET"] = SIGNING_SECRET
        elif name == "gateway":
            env["GATEWAY_AUTH_URL"] = p["auth"].url if "auth" in p else "http://127.0.0.1:9"
            env["GATEWAY_USERS_URL"] = p["users"].url if "users" in p else "http://127.0.0.1:9"
        for key, value in self.overrides.get(name, {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def start(self, wait_ready: bool = True) -> Stack:
        for name in self.names:
            if name in _DATABASES:
                self.database_urls[name] = self.postgres.create_database(
                    f"{name}_{uuid.uuid4().hex[:10]}"
                )
        for name in self.names:
            proc = self.processes[name]
            proc.env = self._env(name)
            proc.start()
        if wait_ready:
            for name in self.names:
                self.processes[name].wait_ready()
        return self

    def stop(self) -> None:
        for name in reversed(self.names):
            self.processes[name].stop()

    # Convenience for tests -------------------------------------------------------------

    @property
    def gateway(self) -> str:
        return self.processes["gateway"].url

    def login(self, username: str | None = None, password: str = "a-strong-password-1") -> str:
        username = username or f"user_{uuid.uuid4().hex[:8]}"
        reg = HTTP.post(
            f"{self.gateway}/api/auth/register",
            json={"username": username, "password": password},
        )
        assert reg.status_code == 201, reg.text
        tok = HTTP.post(
            f"{self.gateway}/api/auth/token",
            json={"username": username, "password": password},
        )
        assert tok.status_code == 200, tok.text
        return str(tok.json()["access_token"])

    def logs_with_correlation_id(self, correlation_id: str) -> dict[str, list[dict[str, Any]]]:
        return {
            name: [r for r in proc.logs() if r.get("correlation_id") == correlation_id]
            for name, proc in self.processes.items()
        }
