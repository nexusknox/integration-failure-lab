"""Scenario 06: the gateway waits longer for upstreams than clients wait for the gateway.

See scenarios/06-timeout-budget/README.md.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.stack import Stack

pytestmark = [pytest.mark.integration, pytest.mark.scenario]

UPSTREAM_LATENCY_MS = 3000  # injected into users (USERS_FAULT_LATENCY_MS)
CLIENT_TIMEOUT_S = 2.0


def _stack(postgres: PostgresCluster, log_dir: Path, gateway_timeout_s: float) -> Stack:
    return Stack(
        postgres,
        log_dir,
        overrides={
            "users": {"USERS_FAULT_LATENCY_MS": str(UPSTREAM_LATENCY_MS)},
            "gateway": {"GATEWAY_UPSTREAM_TIMEOUT_SECONDS": str(gateway_timeout_s)},
        },
    ).start()


def _wait_for_user(stack: Stack, email: str, within_s: float = 10) -> bool:
    """Check the users service directly (operator view), bypassing the gateway's timeout."""
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        resp = http.get(
            f"{stack['users'].url}/users",
            headers={"X-Authenticated-Subject": "ops"},
            timeout=10,
        )
        if any(u["email"] == email for u in resp.json()["items"]):
            return True
        time.sleep(0.5)
    return False


def test_reproduce_client_gives_up_first_and_sees_nothing_useful(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = _stack(postgres, service_logs, gateway_timeout_s=10)
    try:
        token = stack.login()
        auth = {"Authorization": f"Bearer {token}"}

        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout):
            http.get(
                f"{stack.gateway}/api/users",
                headers={**auth, "X-Correlation-ID": "s06-read"},
                timeout=CLIENT_TIMEOUT_S,
            )
        assert time.monotonic() - started < CLIENT_TIMEOUT_S + 1
        # No status, no error code, no correlation ID came back to the client.

        # Meanwhile the gateway finished the request and logged it as a success.
        done = stack["gateway"].wait_for_log(
            lambda r: r.get("correlation_id") == "s06-read" and r.get("event") == "http.request"
        )
        assert done["status"] == 200
        assert done["duration_ms"] >= UPSTREAM_LATENCY_MS

        # The dangerous part: a write the client believes failed actually happened.
        email = f"dup-{uuid.uuid4().hex[:6]}@example.com"
        body = {"email": email, "full_name": "Twice"}
        with pytest.raises(httpx.ReadTimeout):
            http.post(
                f"{stack.gateway}/api/users", json=body, headers=auth, timeout=CLIENT_TIMEOUT_S
            )
        assert _wait_for_user(stack, email)
        retry = http.post(f"{stack.gateway}/api/users", json=body, headers=auth, timeout=10)
        assert retry.status_code == 409
        assert retry.json()["error"]["code"] == "email_taken"
    finally:
        stack.stop()


def test_fix_gateway_timeout_inside_client_budget_returns_actionable_504(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = _stack(postgres, service_logs, gateway_timeout_s=1.0)
    try:
        token = stack.login()
        started = time.monotonic()
        resp = http.get(
            f"{stack.gateway}/api/users",
            headers={"Authorization": f"Bearer {token}", "X-Correlation-ID": "s06-fixed"},
            timeout=CLIENT_TIMEOUT_S,
        )
        elapsed = time.monotonic() - started
        assert resp.status_code == 504
        error = resp.json()["error"]
        assert error["code"] == "upstream_timeout"
        assert error["correlation_id"] == "s06-fixed"
        assert error["details"] == [{"upstream": "users", "timeout_s": 1.0}]
        assert 1.0 <= elapsed < CLIENT_TIMEOUT_S

        logged = stack["gateway"].find_logs("gateway.upstream_timeout", correlation_id="s06-fixed")
        assert logged and logged[0]["upstream"] == "users"
    finally:
        stack.stop()


def test_fix_504_on_a_write_means_outcome_unknown(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    """Honest limitation: the gateway's timeout does not cancel work already sent upstream."""
    stack = _stack(postgres, service_logs, gateway_timeout_s=1.0)
    try:
        token = stack.login()
        email = f"unknown-{uuid.uuid4().hex[:6]}@example.com"
        resp = http.post(
            f"{stack.gateway}/api/users",
            json={"email": email, "full_name": "Maybe Created"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=CLIENT_TIMEOUT_S,
        )
        assert resp.status_code == 504
        # Users finishes the insert after the gateway gave up; the client must reconcile.
        assert _wait_for_user(stack, email)
    finally:
        stack.stop()
