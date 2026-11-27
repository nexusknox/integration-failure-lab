from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.postgres import PostgresCluster, PostgresUnavailable


def _require_postgres() -> bool:
    return os.environ.get("IFL_REQUIRE_POSTGRES") == "1"


def make_cluster(base: Path) -> PostgresCluster:
    """Create and start a cluster, or skip (fail in CI, where IFL_REQUIRE_POSTGRES=1)."""
    try:
        cluster = PostgresCluster(base)
    except PostgresUnavailable as exc:
        if _require_postgres():
            pytest.fail(f"PostgreSQL required but unavailable: {exc}")
        pytest.skip(str(exc))
    cluster.start()
    return cluster


@pytest.fixture(scope="session")
def postgres(tmp_path_factory: pytest.TempPathFactory) -> Iterator[PostgresCluster]:
    """One shared cluster; tests isolate themselves with fresh databases."""
    cluster = make_cluster(tmp_path_factory.mktemp("pg"))
    yield cluster
    if cluster.is_running():
        cluster.stop()


@pytest.fixture
def fresh_db(postgres: PostgresCluster) -> str:
    return postgres.create_database(f"t_{uuid.uuid4().hex[:12]}")


@pytest.fixture
def service_logs(tmp_path: Path) -> Path:
    path = tmp_path / "service-logs"
    path.mkdir()
    return path
