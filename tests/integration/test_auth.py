"""Auth service as a real process against a real database."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import psycopg
import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.services import ServiceProcess

pytestmark = pytest.mark.integration

PEPPER = "auth-test-pepper-0123456789"


def start_auth(dsn: str, log_dir: Path, **extra: str) -> ServiceProcess:
    env = {"AUTH_DATABASE_URL": dsn, "AUTH_TOKEN_PEPPER": PEPPER, **extra}
    svc = ServiceProcess("auth", env, log_dir).start()
    svc.wait_ready()
    return svc


@pytest.fixture(scope="module")
def auth_db(postgres: PostgresCluster) -> str:
    return postgres.create_database(f"auth_{uuid.uuid4().hex[:8]}")


@pytest.fixture(scope="module")
def auth(auth_db: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[ServiceProcess]:
    svc = start_auth(auth_db, tmp_path_factory.mktemp("auth-logs"))
    yield svc
    svc.stop()


def _register(auth: ServiceProcess, username: str, password: str) -> httpx.Response:
    return http.post(f"{auth.url}/auth/register", json={"username": username, "password": password})


def _login(auth: ServiceProcess, username: str, password: str) -> httpx.Response:
    return http.post(f"{auth.url}/auth/token", json={"username": username, "password": password})


def test_register_login_introspect(auth: ServiceProcess) -> None:
    assert _register(auth, "alice", "correct-horse-battery").status_code == 201
    login = _login(auth, "alice", "correct-horse-battery")
    assert login.status_code == 200
    body = login.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900

    info = http.post(f"{auth.url}/auth/introspect", json={"token": body["access_token"]}).json()
    assert info["active"] is True
    assert info["sub"] == "alice"


def test_duplicate_username_is_conflict(auth: ServiceProcess) -> None:
    assert _register(auth, "bob", "a-long-enough-password").status_code == 201
    resp = _register(auth, "bob", "another-long-password")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "username_taken"


def test_weak_password_rejected_without_echo(auth: ServiceProcess) -> None:
    resp = _register(auth, "carol", "short-pw")
    assert resp.status_code == 422
    assert resp.json()["error"]["details"][0]["loc"] == ["body", "password"]
    assert "short-pw" not in resp.text


def test_wrong_password_and_unknown_user_are_indistinguishable(auth: ServiceProcess) -> None:
    _register(auth, "dave", "dave-password-123")
    wrong = _login(auth, "dave", "not-daves-password")
    unknown = _login(auth, "nobody-here", "whatever-password")
    assert wrong.status_code == unknown.status_code == 401
    assert (
        wrong.json()["error"]["code"] == unknown.json()["error"]["code"] == ("invalid_credentials")
    )
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_unknown_token_is_inactive(auth: ServiceProcess) -> None:
    info = http.post(f"{auth.url}/auth/introspect", json={"token": "made-up"}).json()
    assert info == {"active": False, "sub": None, "expires_at": None, "reason": "token_unknown"}


def test_tokens_and_passwords_are_not_stored_or_logged_in_clear(
    auth: ServiceProcess, auth_db: str
) -> None:
    _register(auth, "erin", "erin-secret-password")
    token = _login(auth, "erin", "erin-secret-password").json()["access_token"]
    with psycopg.connect(auth_db) as conn:
        stored = conn.execute("SELECT token_hash FROM tokens WHERE username = 'erin'").fetchone()
        pw = conn.execute(
            "SELECT password_hash FROM credentials WHERE username = 'erin'"
        ).fetchone()
    assert stored is not None and stored[0] != token and len(stored[0]) == 64
    assert pw is not None and pw[0].startswith("scrypt$") and "erin-secret" not in pw[0]
    logs = auth.log_text()
    assert token not in logs
    assert "erin-secret-password" not in logs
    assert auth.find_logs("auth.token_issued", username="erin")


def test_token_expires_after_ttl(auth_db: str, service_logs: Path) -> None:
    short = start_auth(auth_db, service_logs, AUTH_TOKEN_TTL_SECONDS="1")
    try:
        _register(short, "frank", "frank-password-1")
        token = _login(short, "frank", "frank-password-1").json()["access_token"]
        assert http.post(f"{short.url}/auth/introspect", json={"token": token}).json()["active"]
        time.sleep(1.5)
        info = http.post(f"{short.url}/auth/introspect", json={"token": token}).json()
        assert info["active"] is False
        assert info["reason"] == "token_expired"
        assert short.find_logs("auth.token_rejected", reason="token_expired", username="frank")
    finally:
        short.stop()


def test_readiness_reports_database(auth: ServiceProcess) -> None:
    body = http.get(f"{auth.url}/health/ready").json()
    assert body["status"] == "ready"
    assert body["checks"]["database"]["status"] == "ok"
