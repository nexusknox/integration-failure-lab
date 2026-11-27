"""PostgreSQL access: connection pool, background migrations and failure classification.

Design points (see ADR-0001):

- The pool opens without waiting, so the service starts and answers health checks even when
  the database is unreachable. Migrations retry in the background with capped backoff.
- Every checkout validates the connection (``check_connection``), so after a database restart
  stale connections are discarded instead of failing the next request.
- Request handlers get a connection through :meth:`Database.connection`, which turns pool
  timeouts and connection failures into ``503 dependency_unavailable`` quickly instead of
  hanging until the client gives up.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from importlib import resources
from typing import Any

import psycopg
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from ifl.common.errors import ServiceError
from ifl.common.health import CheckResult
from ifl.common.logs import log_event

logger = logging.getLogger("ifl.db")

_MIGRATION_LOCK_KEY = 0x1F1_0001  # arbitrary constant shared by every service's runner


def classify_db_error(exc: BaseException) -> str:
    """Map a database failure to a short, safe reason string for readiness and error bodies."""
    if isinstance(exc, PoolTimeout):
        return "pool_timeout"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, psycopg.Error):
        state = exc.sqlstate or ""
        text = str(exc).lower()
        if state in {"28P01", "28000"} or "password authentication failed" in text:
            return "authentication_failed"
        if state == "3D000" or ("database" in text and "does not exist" in text):
            return "database_missing"
        if "connection refused" in text:
            return "connection_refused"
        if "timeout expired" in text:
            return "connect_timeout"
        if "could not translate host name" in text or "name or service not known" in text:
            return "dns_failure"
        if state.startswith("57P"):  # admin_shutdown, crash_shutdown, cannot_connect_now
            return "server_shutting_down"
        if isinstance(exc, psycopg.OperationalError):
            return "operational_error"
        return "database_error"
    return "unexpected_error"


def _migration_files(package: str) -> list[tuple[str, str]]:
    root = resources.files(package)
    files = sorted((p for p in root.iterdir() if p.name.endswith(".sql")), key=lambda p: p.name)
    return [(p.name.removesuffix(".sql"), p.read_text(encoding="utf-8")) for p in files]


async def apply_migrations(conn: psycopg.AsyncConnection[Any], package: str) -> list[str]:
    """Apply pending ``*.sql`` files from ``package`` in name order; return versions applied.

    Runs in one transaction under an advisory lock, so concurrent starters serialise and a
    failed migration leaves no partial state.
    """
    applied_now: list[str] = []
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_KEY,))
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        done = {row[0] for row in await cur.fetchall()}
        for version, sql_text in _migration_files(package):
            if version in done:
                continue
            # Migration files are package data written by us, not user input.
            await conn.execute(sql_text)
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied_now.append(version)
    return applied_now


class Database:
    def __init__(
        self,
        dsn: str,
        service: str,
        migrations_package: str,
        *,
        connect_timeout_s: int = 2,
        acquire_timeout_s: float = 2.0,
        max_size: int = 5,
        reconnect_timeout_s: float = 5.0,
    ) -> None:
        self.migrations_package = migrations_package
        self._dsn = dsn
        self._connect_timeout_s = connect_timeout_s
        self.pool: AsyncConnectionPool[psycopg.AsyncConnection[Any]] = AsyncConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=max_size,
            open=False,
            timeout=acquire_timeout_s,
            check=AsyncConnectionPool.check_connection,
            # psycopg_pool doubles its reconnect delay without a cap until reconnect_timeout
            # expires. A long timeout means that after a few minutes of outage the next retry
            # is minutes away, so the service stays down long after the database is back.
            # A short timeout abandons the retry chain; the next waiting request (a handler,
            # the readiness check or the migration loop) starts a fresh one at a 1 s delay.
            reconnect_timeout=reconnect_timeout_s,
            kwargs={
                "connect_timeout": connect_timeout_s,
                "application_name": f"ifl-{service}",
                # Timestamps in API responses and logs are always UTC, whatever the server's
                # default zone is.
                "options": "-c TimeZone=UTC",
            },
            name=f"ifl-{service}",
        )
        self.migrated = asyncio.Event()
        self.last_error: str | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.pool.open(wait=False)
        self._task = asyncio.create_task(self._migrate_until_done(), name="db-migrations")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        await self.pool.close()

    async def diagnose(self, exc: BaseException) -> str:
        """Classify a failure; for a pool timeout, find out what is actually wrong.

        A pool timeout hides its cause: the pool may be saturated, or every connection attempt
        may be failing. One direct connection attempt tells the two apart and, when the
        database is the problem, yields the real reason (refused, bad password, ...). Only
        used on failure paths (readiness, migrations), never per request.
        """
        if not isinstance(exc, PoolTimeout):
            return classify_db_error(exc)
        try:
            probe = await psycopg.AsyncConnection.connect(
                self._dsn, connect_timeout=self._connect_timeout_s
            )
        except Exception as probe_exc:
            return classify_db_error(probe_exc)
        await probe.close()
        return "pool_exhausted"

    async def _migrate_until_done(self) -> None:
        delay = 0.5
        while True:
            try:
                async with self.pool.connection() as conn:
                    versions = await apply_migrations(conn, self.migrations_package)
            except Exception as exc:
                self.last_error = await self.diagnose(exc)
                log_event(
                    logger,
                    "db.migrations_failed",
                    logging.WARNING,
                    reason=self.last_error,
                    exc_type=type(exc).__name__,
                    retry_in_s=delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
                continue
            self.last_error = None
            self.migrated.set()
            log_event(logger, "db.migrations_applied", applied=versions)
            return

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        if not self.migrated.is_set():
            raise ServiceError(
                503,
                "dependency_unavailable",
                "Database is not ready",
                [{"dependency": "database", "reason": self.last_error or "migrations_pending"}],
            )
        try:
            async with self.pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError) as exc:
            reason = classify_db_error(exc)
            log_event(
                logger,
                "db.unavailable",
                logging.ERROR,
                reason=reason,
                exc_type=type(exc).__name__,
            )
            raise ServiceError(
                503,
                "dependency_unavailable",
                "Database is unavailable",
                [{"dependency": "database", "reason": reason}],
            ) from exc

    async def check(self) -> CheckResult:
        if not self.migrated.is_set():
            return CheckResult(False, {"reason": self.last_error or "migrations_pending"})
        try:
            async with self.pool.connection(timeout=1.5) as conn:
                await conn.execute("SELECT 1")
        except Exception as exc:
            return CheckResult(False, {"reason": await self.diagnose(exc)})
        stats = self.pool.get_stats()
        return CheckResult(
            True,
            {
                "pool_size": stats.get("pool_size", 0),
                "pool_available": stats.get("pool_available", 0),
                "requests_waiting": stats.get("requests_waiting", 0),
            },
        )
