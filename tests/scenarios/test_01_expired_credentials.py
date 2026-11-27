"""Scenario 01: a client keeps using a bearer token after it expires.

See scenarios/01-expired-credentials/README.md.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ifl.client import GatewayClient
from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.stack import Stack

pytestmark = [pytest.mark.integration, pytest.mark.scenario]

TTL_S = 2
USERNAME = "batch_job"
PASSWORD = "batch-job-password"


@pytest.fixture
def stack(postgres: PostgresCluster, service_logs: Path) -> Iterator[Stack]:
    s = Stack(
        postgres, service_logs, overrides={"auth": {"AUTH_TOKEN_TTL_SECONDS": str(TTL_S)}}
    ).start()
    yield s
    s.stop()


def test_reproduce_naive_client_fails_with_token_expired(stack: Stack) -> None:
    token = stack.login(USERNAME, PASSWORD)
    headers = {"Authorization": f"Bearer {token}"}
    assert http.get(f"{stack.gateway}/api/users", headers=headers).status_code == 200

    time.sleep(TTL_S + 0.5)
    resp = http.get(
        f"{stack.gateway}/api/users", headers={**headers, "X-Correlation-ID": "s01-expired"}
    )

    # Symptom the client sees.
    assert resp.status_code == 401
    error = resp.json()["error"]
    assert error["code"] == "token_expired"
    assert error["correlation_id"] == "s01-expired"
    challenge = resp.headers["WWW-Authenticate"]
    assert 'error="invalid_token"' in challenge
    assert "expired" in challenge

    # Evidence an operator finds by correlation ID: the gateway rejected it, and auth says why.
    trace = stack.logs_with_correlation_id("s01-expired")
    assert any(r.get("event") == "gateway.auth_rejected" for r in trace["gateway"])
    rejected = [r for r in trace["auth"] if r.get("event") == "auth.token_rejected"]
    assert rejected and rejected[0]["reason"] == "token_expired"
    assert rejected[0]["username"] == USERNAME


def test_fix_reference_client_refreshes_and_succeeds(stack: Stack) -> None:
    stack.login(USERNAME, PASSWORD)  # registers the account
    with GatewayClient(stack.gateway, USERNAME, PASSWORD, refresh_margin_s=0.5) as client:
        assert client.request("GET", "/api/users").status_code == 200
        time.sleep(TTL_S + 0.5)
        assert client.request("GET", "/api/users").status_code == 200
        assert client.logins == 2


def test_fix_reactive_retry_when_proactive_refresh_is_defeated(stack: Stack) -> None:
    """Margin 0 and a token that expires server-side first: the 401-retry path must work."""
    stack.login(USERNAME, PASSWORD)
    with GatewayClient(stack.gateway, USERNAME, PASSWORD, refresh_margin_s=-60) as client:
        client.request("GET", "/api/users")
        time.sleep(TTL_S + 0.5)
        resp = client.request("GET", "/api/users")
        assert resp.status_code == 200
        assert client.logins == 2
    assert len(stack["auth"].find_logs("auth.token_rejected", reason="token_expired")) == 1


def test_regression_invalid_token_is_not_reported_as_expired(stack: Stack) -> None:
    resp = http.get(f"{stack.gateway}/api/users", headers={"Authorization": "Bearer forged"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_token"
