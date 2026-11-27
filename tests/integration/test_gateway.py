"""Gateway in front of real auth and users processes."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.stack import Stack

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def stack(postgres: PostgresCluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    s = Stack(postgres, tmp_path_factory.mktemp("gateway-stack")).start()
    yield s
    s.stop()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_end_to_end_create_user_with_one_correlation_id(stack: Stack) -> None:
    token = stack.login("ada_admin")
    resp = http.post(
        f"{stack.gateway}/api/users",
        json={"email": "ada@example.com", "full_name": "Ada Lovelace"},
        headers={**_bearer(token), "X-Correlation-ID": "e2e-create-1"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["created_by"] == "ada_admin"
    assert resp.headers["X-Correlation-ID"] == "e2e-create-1"

    # The same ID reached every hop: gateway -> auth (introspect) -> users.
    by_service = stack.logs_with_correlation_id("e2e-create-1")
    assert any(r["path"] == "/api/users" for r in by_service["gateway"] if "path" in r)
    assert any(r.get("path") == "/auth/introspect" for r in by_service["auth"])
    assert any(r.get("event") == "user.created" for r in by_service["users"])

    fetched = http.get(f"{stack.gateway}/api/users/{resp.json()['id']}", headers=_bearer(token))
    assert fetched.status_code == 200
    assert fetched.json()["email"] == "ada@example.com"


def test_missing_token_gets_bearer_challenge(stack: Stack) -> None:
    resp = http.get(f"{stack.gateway}/api/users")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "missing_credentials"
    assert resp.headers["WWW-Authenticate"].startswith("Bearer")


@pytest.mark.parametrize("header", ["Bearer made-up-token", "Bearer", "Basic dXNlcjpwdw=="])
def test_bad_tokens_are_rejected(stack: Stack, header: str) -> None:
    resp = http.get(f"{stack.gateway}/api/users", headers={"Authorization": header})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] in {"invalid_token", "missing_credentials"}


def test_upstream_client_errors_pass_through_intact(stack: Stack) -> None:
    token = stack.login()
    invalid = http.post(
        f"{stack.gateway}/api/users",
        json={"email": "x@example.com", "name": "v1 field"},
        headers=_bearer(token),
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    locs = {tuple(d["loc"]) for d in invalid.json()["error"]["details"]}
    assert ("body", "full_name") in locs and ("body", "name") in locs

    missing = http.get(
        f"{stack.gateway}/api/users/00000000-0000-0000-0000-000000000000",
        headers=_bearer(token),
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "user_not_found"


def test_path_traversal_ids_are_rejected_at_the_gateway(stack: Stack) -> None:
    token = stack.login()
    resp = http.get(f"{stack.gateway}/api/users/..%2E", headers=_bearer(token))
    assert resp.status_code in {404, 422}
    assert resp.json()["error"]["code"] in {"validation_error", "not_found"}


def test_readiness_checks_upstream_identity(stack: Stack) -> None:
    body = http.get(f"{stack.gateway}/health/ready").json()
    assert body["status"] == "ready"
    assert set(body["checks"]) == {"auth", "users"}


def test_users_down_gives_503_upstream_unavailable(
    postgres: PostgresCluster, tmp_path_factory: pytest.TempPathFactory
) -> None:
    s = Stack(postgres, tmp_path_factory.mktemp("gateway-down")).start()
    try:
        token = s.login()
        s["users"].stop()
        resp = http.get(f"{s.gateway}/api/users", headers=_bearer(token))
        assert resp.status_code == 503
        err = resp.json()["error"]
        assert err["code"] == "upstream_unavailable"
        assert err["details"][0]["upstream"] == "users"
        assert err["correlation_id"] == resp.headers["X-Correlation-ID"]

        ready = http.get(f"{s.gateway}/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["users"]["reason"] == "unreachable"
        assert ready.json()["checks"]["auth"]["status"] == "ok"
    finally:
        s.stop()
