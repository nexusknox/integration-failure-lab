"""Database layer against a real PostgreSQL server."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest

from ifl.common.db import Database, apply_migrations, classify_db_error
from ifl.common.errors import ServiceError
from tests.conftest import make_cluster
from tests.support.postgres import PostgresCluster, free_port

pytestmark = pytest.mark.integration

SAMPLE = "tests.integration.sample_migrations"
BROKEN = "tests.integration.broken_migrations"


def _versions(dsn: str) -> list[str]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    return [r[0] for r in rows]


async def _apply(dsn: str, package: str) -> list[str]:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        return await apply_migrations(conn, package)


def test_migrations_apply_in_order_and_are_idempotent(fresh_db: str) -> None:
    assert asyncio.run(_apply(fresh_db, SAMPLE)) == ["001_create_items", "002_add_created_at"]
    assert asyncio.run(_apply(fresh_db, SAMPLE)) == []
    assert _versions(fresh_db) == ["001_create_items", "002_add_created_at"]


def test_concurrent_migrators_apply_each_version_once(fresh_db: str) -> None:
    results: list[list[str]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(asyncio.run(_apply(fresh_db, SAMPLE)))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    # Exactly one worker did the work; the others found nothing pending.
    assert sorted(len(r) for r in results) == [0, 0, 0, 2]


def test_failed_migration_leaves_no_partial_state(fresh_db: str) -> None:
    with pytest.raises(psycopg.errors.UndefinedTable):
        asyncio.run(_apply(fresh_db, BROKEN))
    with psycopg.connect(fresh_db) as conn:
        assert conn.execute("SELECT to_regclass('items')").fetchone() == (None,)
        assert conn.execute("SELECT to_regclass('schema_migrations')").fetchone() == (None,)


def _connect_error(dsn: str) -> BaseException:
    try:
        psycopg.connect(dsn, connect_timeout=2).close()
    except psycopg.Error as exc:
        return exc
    raise AssertionError("connection unexpectedly succeeded")


def test_classify_real_connection_failures(postgres: PostgresCluster) -> None:
    refused = f"postgresql://postgres:x@127.0.0.1:{free_port()}/postgres"
    assert classify_db_error(_connect_error(refused)) == "connection_refused"
    wrong_password = postgres.dsn(password="definitely-wrong")
    assert classify_db_error(_connect_error(wrong_password)) == "authentication_failed"
    missing = postgres.dsn("no_such_database")
    assert classify_db_error(_connect_error(missing)) == "database_missing"


async def _wait_for(predicate: Any, within_s: float = 15.0) -> None:
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.2)
    raise AssertionError("condition not met in time")


def test_database_starts_without_server_and_recovers_from_outage(tmp_path: Path) -> None:
    cluster = make_cluster(tmp_path)
    dsn = cluster.create_database("outage")
    cluster.stop()

    async def scenario() -> None:
        db = Database(dsn, "test", SAMPLE, acquire_timeout_s=1.0)
        await db.start()
        try:
            # Server down at startup: the service runs, but reports why it is not ready.
            await _wait_for(lambda: _reason_is(db, "connection_refused"))
            with pytest.raises(ServiceError) as info:
                async with db.connection():
                    pass
            assert info.value.status_code == 503

            cluster.start()
            await _wait_for(lambda: _is_ok(db))

            # Outage after startup: requests fail fast with 503 rather than hanging.
            cluster.stop()
            started = time.monotonic()
            with pytest.raises(ServiceError) as info:
                async with db.connection() as conn:
                    await conn.execute("SELECT 1")
            assert info.value.status_code == 503
            assert info.value.code == "dependency_unavailable"
            assert time.monotonic() - started < 5
            assert not (await db.check()).ok

            # Recovery without restarting the service.
            cluster.start()
            await _wait_for(lambda: _is_ok(db))
            async with db.connection() as conn:
                cur = await conn.execute("SELECT count(*) FROM items")
                assert await cur.fetchone() == (0,)
        finally:
            await db.stop()

    try:
        asyncio.run(scenario())
    finally:
        if cluster.is_running():
            cluster.stop()


async def _is_ok(db: Database) -> bool:
    return (await db.check()).ok


async def _reason_is(db: Database, reason: str) -> bool:
    return (await db.check()).detail.get("reason") == reason


def test_saturated_pool_is_reported_as_exhausted_not_as_database_down(fresh_db: str) -> None:
    async def scenario() -> None:
        db = Database(fresh_db, "test", SAMPLE, max_size=1, acquire_timeout_s=0.5)
        await db.start()
        try:
            await _wait_for(lambda: _is_ok(db))
            async with db.connection():
                # The only connection is checked out; the database itself is healthy.
                result = await db.check()
            assert result.ok is False
            assert result.detail == {"reason": "pool_exhausted"}
        finally:
            await db.stop()

    asyncio.run(scenario())
