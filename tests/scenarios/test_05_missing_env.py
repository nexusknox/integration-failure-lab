"""Scenario 05: services deployed with missing or invalid environment variables.

See scenarios/05-missing-env/README.md.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.services import ServiceProcess
from tests.support.stack import DIAGNOSTICS_TOKEN

pytestmark = [pytest.mark.integration, pytest.mark.scenario]

EX_CONFIG = 78
PEPPER = "scenario-05-pepper-0123456789"


def _config_error(proc: ServiceProcess) -> dict[str, Any]:
    started = time.monotonic()
    code = proc.wait_exit(timeout=15)
    elapsed = time.monotonic() - started
    assert code == EX_CONFIG, proc.log_text()
    assert elapsed < 10
    lines = [r for r in proc.logs() if r.get("event") == "config.invalid"]
    assert len(lines) == 1, proc.log_text()
    return lines[0]


def _problems(record: dict[str, Any]) -> dict[str, str]:
    return {p["variable"]: p["problem"] for p in record["problems"]}


@pytest.fixture
def auth_dsn(postgres: PostgresCluster) -> str:
    return postgres.create_database(f"auth_{uuid.uuid4().hex[:8]}")


def test_reproduce_missing_secret_stops_auth_at_startup(auth_dsn: str, service_logs: Path) -> None:
    proc = ServiceProcess("auth", {"AUTH_DATABASE_URL": auth_dsn}, service_logs).start(wait=False)
    record = _config_error(proc)
    assert record["service"] == "auth"
    assert _problems(record) == {"AUTH_TOKEN_PEPPER": "missing"}
    # The database URL was set and contains a password; it must not be printed.
    assert "ifl-test-superuser" not in proc.log_text()
    # The server never started listening.
    assert not proc.find_logs("service.starting")


def test_reproduce_all_problems_reported_at_once(service_logs: Path) -> None:
    proc = ServiceProcess(
        "gateway",
        {"GATEWAY_AUTH_URL": "auth:8001", "GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "5s"},
        service_logs,
    ).start(wait=False)
    assert _problems(_config_error(proc)) == {
        "GATEWAY_AUTH_URL": "url_scheme",  # "auth:8001" parses with scheme "auth"
        "GATEWAY_USERS_URL": "missing",
        "GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "float_parsing",
    }


def test_reproduce_weak_secret_and_inconsistent_settings(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    weak = ServiceProcess(
        "auth",
        {"AUTH_DATABASE_URL": "postgresql://x@db/auth", "AUTH_TOKEN_PEPPER": "changeme"},
        service_logs,
    ).start(wait=False)
    record = _config_error(weak)
    assert _problems(record) == {"AUTH_TOKEN_PEPPER": "too_short"}
    assert "changeme" not in weak.log_text()

    inconsistent = ServiceProcess(
        "webhooks",
        {
            "WEBHOOKS_DATABASE_URL": "postgresql://x@db/w",
            "WEBHOOKS_SIGNING_SECRET": "s" * 32,
            "WEBHOOKS_DELIVERY_TIMEOUT_SECONDS": "30",
            "WEBHOOKS_LEASE_SECONDS": "10",
        },
        service_logs,
    ).start(wait=False)
    problem = _config_error(inconsistent)["problems"][0]
    assert problem["problem"] == "value_error"
    assert "WEBHOOKS_LEASE_SECONDS must exceed" in problem["message"]


def test_reproduce_optional_variable_silently_disables_a_feature(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    """The quiet variant: nothing fails, events just stop. Startup log and diagnostics show it."""
    dsn = postgres.create_database(f"users_{uuid.uuid4().hex[:8]}")
    proc = ServiceProcess(
        "users",
        {"USERS_DATABASE_URL": dsn, "USERS_DIAGNOSTICS_TOKEN": DIAGNOSTICS_TOKEN},
        service_logs,
    ).start()
    try:
        proc.wait_ready()
        warning = proc.find_logs("events.disabled")
        assert warning and warning[0]["level"] == "warning"
        assert warning[0]["reason"] == "USERS_WEBHOOKS_URL unset"
        diag = http.get(
            f"{proc.url}/diagnostics/config", headers={"X-Diagnostics-Token": DIAGNOSTICS_TOKEN}
        ).json()
        row = next(r for r in diag["config"] if r["variable"] == "USERS_WEBHOOKS_URL")
        assert row == {
            "variable": "USERS_WEBHOOKS_URL",
            "value": None,
            "secret": False,
            "source": "default",
        }
    finally:
        proc.stop()


def test_fix_complete_configuration_starts_and_becomes_ready(
    auth_dsn: str, service_logs: Path
) -> None:
    proc = ServiceProcess(
        "auth", {"AUTH_DATABASE_URL": auth_dsn, "AUTH_TOKEN_PEPPER": PEPPER}, service_logs
    ).start()
    try:
        assert proc.wait_ready()["status"] == "ready"
    finally:
        proc.stop()


def test_regression_error_line_is_machine_readable(service_logs: Path) -> None:
    proc = ServiceProcess("receiver", {}, service_logs).start(wait=False)
    proc.wait_exit()
    raw = [line for line in proc.log_text().splitlines() if "config.invalid" in line]
    assert len(raw) == 1
    parsed = json.loads(raw[0])
    assert parsed["level"] == "critical"
    assert parsed["exit_code"] == EX_CONFIG
    assert parsed["problems"] == [
        {
            "variable": "RECEIVER_SIGNING_SECRET",
            "problem": "missing",
            "message": "Field required",
        }
    ]
