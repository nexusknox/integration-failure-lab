"""Users service as a real process against a real database."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.postgres import PostgresCluster, free_port
from tests.support.services import HTTP as http
from tests.support.services import ServiceProcess

pytestmark = pytest.mark.integration

SUBJECT = {"X-Authenticated-Subject": "tester"}


def start_users(dsn: str, log_dir: Path, **extra: str) -> ServiceProcess:
    svc = ServiceProcess("users", {"USERS_DATABASE_URL": dsn, **extra}, log_dir).start()
    svc.wait_ready()
    return svc


@pytest.fixture(scope="module")
def users(
    postgres: PostgresCluster, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[ServiceProcess]:
    dsn = postgres.create_database(f"users_{uuid.uuid4().hex[:8]}")
    svc = start_users(dsn, tmp_path_factory.mktemp("users-logs"))
    yield svc
    svc.stop()


def test_create_get_and_list(users: ServiceProcess) -> None:
    created = http.post(
        f"{users.url}/users",
        json={"email": "ada@example.com", "full_name": "Ada Lovelace"},
        headers=SUBJECT,
    )
    assert created.status_code == 201
    user = created.json()
    assert user["created_by"] == "tester"

    fetched = http.get(f"{users.url}/users/{user['id']}", headers=SUBJECT)
    assert fetched.status_code == 200
    assert fetched.json() == user

    listed = http.get(f"{users.url}/users", headers=SUBJECT).json()["items"]
    assert user["id"] in {u["id"] for u in listed}


def test_email_uniqueness_is_case_insensitive(users: ServiceProcess) -> None:
    body = {"email": "grace@example.com", "full_name": "Grace Hopper"}
    assert http.post(f"{users.url}/users", json=body, headers=SUBJECT).status_code == 201
    dup = http.post(
        f"{users.url}/users",
        json={**body, "email": "Grace@Example.com"},
        headers=SUBJECT,
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "email_taken"


def test_v1_payload_gets_field_level_errors(users: ServiceProcess) -> None:
    resp = http.post(
        f"{users.url}/users",
        json={"email": "not-an-email", "name": "Old Client"},
        headers=SUBJECT,
    )
    assert resp.status_code == 422
    details = {(tuple(d["loc"]), d["type"]) for d in resp.json()["error"]["details"]}
    assert details == {
        (("body", "email"), "value_error"),
        (("body", "full_name"), "missing"),
        (("body", "name"), "extra_forbidden"),
    }


def test_unknown_and_malformed_ids(users: ServiceProcess) -> None:
    missing = http.get(f"{users.url}/users/{uuid.uuid4()}", headers=SUBJECT)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "user_not_found"
    malformed = http.get(f"{users.url}/users/not-a-uuid", headers=SUBJECT)
    assert malformed.status_code == 422


def test_requests_without_subject_are_rejected(users: ServiceProcess) -> None:
    resp = http.get(f"{users.url}/users")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "missing_subject"


def test_event_publish_failure_is_logged_but_user_is_created(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    """Documents the known dual-write limitation: the user exists, the event is lost."""
    dsn = postgres.create_database(f"users_{uuid.uuid4().hex[:8]}")
    dead_webhooks = f"http://127.0.0.1:{free_port()}"
    svc = start_users(dsn, service_logs, USERS_WEBHOOKS_URL=dead_webhooks)
    try:
        resp = http.post(
            f"{svc.url}/users",
            json={"email": "lost@example.com", "full_name": "Lost Event"},
            headers={**SUBJECT, "X-Correlation-ID": "dual-write-1"},
        )
        assert resp.status_code == 201
        failure = svc.wait_for_log(lambda r: r.get("event") == "event.publish_failed")
        assert failure["correlation_id"] == "dual-write-1"
        assert failure["exc_type"] == "ConnectError"
    finally:
        svc.stop()
