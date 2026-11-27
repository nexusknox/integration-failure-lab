"""Scenario 03: the database becomes unreachable, or was never reachable.

See scenarios/03-database-unavailable/README.md.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest

from tests.conftest import make_cluster
from tests.support.postgres import PostgresCluster, free_port
from tests.support.services import HTTP as http
from tests.support.services import ServiceProcess
from tests.support.stack import DIAGNOSTICS_TOKEN, Stack

pytestmark = [pytest.mark.integration, pytest.mark.scenario]


def test_reproduce_outage_and_verify_recovery_without_restart(tmp_path: Path) -> None:
    cluster = make_cluster(tmp_path / "pg")
    logs = tmp_path / "logs"
    logs.mkdir()
    stack = Stack(cluster, logs).start()
    try:
        token = stack.login()
        auth = {"Authorization": f"Bearer {token}"}
        users_pid = stack["users"].proc.pid if stack["users"].proc else None
        assert http.get(f"{stack.gateway}/api/users", headers=auth).status_code == 200

        cluster.stop()

        # Symptom: fast 503s, not hangs. Auth is hit first (token introspection) and its
        # database is the same server, so the gateway reports auth as the failing dependency.
        started = time.monotonic()
        resp = http.get(
            f"{stack.gateway}/api/users", headers={**auth, "X-Correlation-ID": "s03-outage"}
        )
        elapsed = time.monotonic() - started
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "dependency_unavailable"
        assert resp.json()["error"]["details"][0]["upstream"] == "auth"
        assert elapsed < 6, f"took {elapsed:.1f}s"

        # Calling users directly shows its own view of the same outage.
        direct = http.get(f"{stack['users'].url}/users", headers={"X-Authenticated-Subject": "ops"})
        assert direct.status_code == 503
        assert direct.json()["error"]["details"][0]["dependency"] == "database"

        # Liveness stays green (no restart loop); readiness says exactly why.
        assert http.get(f"{stack['users'].url}/health/live").status_code == 200
        ready = http.get(f"{stack['users'].url}/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["database"]["reason"] == "connection_refused"
        assert stack["auth"].find_logs("db.unavailable")

        # Fix: bring the database back. Services recover on their own.
        cluster.start()
        stack["users"].wait_ready()
        stack["auth"].wait_ready()
        assert http.get(f"{stack.gateway}/api/users", headers=auth).status_code == 200
        assert stack["users"].proc is not None and stack["users"].proc.pid == users_pid
    finally:
        stack.stop()
        if cluster.is_running():
            cluster.stop()


def _misconfigured_dsn(postgres: PostgresCluster, dbname: str, mistake: str) -> str:
    if mistake == "wrong-password":
        return postgres.dsn(dbname, password="last-quarters-password")
    if mistake == "wrong-database":
        return postgres.dsn("users_prod_typo")
    return f"postgresql://postgres:x@127.0.0.1:{free_port()}/{dbname}"


@pytest.mark.parametrize(
    ("mistake", "reason"),
    [
        ("wrong-password", "authentication_failed"),
        ("wrong-database", "database_missing"),
        ("wrong-port", "connection_refused"),
    ],
)
def test_reproduce_misconfigured_url_and_verify_fix(
    postgres: PostgresCluster, service_logs: Path, mistake: str, reason: str
) -> None:
    dbname = f"users_{uuid.uuid4().hex[:8]}"
    good_dsn = postgres.create_database(dbname)
    env = {"USERS_DIAGNOSTICS_TOKEN": DIAGNOSTICS_TOKEN}
    broken = ServiceProcess(
        "users",
        {**env, "USERS_DATABASE_URL": _misconfigured_dsn(postgres, dbname, mistake)},
        service_logs,
    ).start()
    try:
        deadline = time.monotonic() + 15
        body: dict[str, object] = {}
        while time.monotonic() < deadline:
            body = http.get(f"{broken.url}/health/ready").json()
            if body["checks"]["database"].get("reason") == reason:  # type: ignore[index]
                break
            time.sleep(0.3)
        assert body["checks"]["database"]["reason"] == reason  # type: ignore[index]

        # Safe config inspection: host, port, user and database are visible; password is not.
        diag = http.get(
            f"{broken.url}/diagnostics/config", headers={"X-Diagnostics-Token": DIAGNOSTICS_TOKEN}
        )
        row = next(r for r in diag.json()["config"] if r["variable"] == "USERS_DATABASE_URL")
        assert row["value"].startswith("postgresql://postgres:***@127.0.0.1:")
        assert "last-quarters-password" not in diag.text
        assert "last-quarters-password" not in broken.log_text()

        warning = broken.wait_for_log(lambda r: r.get("event") == "db.migrations_failed")
        assert warning["reason"] == reason
    finally:
        broken.stop()

    fixed = ServiceProcess("users", {**env, "USERS_DATABASE_URL": good_dsn}, service_logs).start()
    try:
        assert fixed.wait_ready()["checks"]["database"]["status"] == "ok"
    finally:
        fixed.stop()
