"""Delivery worker: claims due deliveries from PostgreSQL and sends them.

Claiming uses ``FOR UPDATE SKIP LOCKED`` plus a lease (``locked_until``), so several workers
can run without double-sending, and a delivery held by a crashed worker becomes claimable
again when its lease expires. ``attempts`` is incremented at claim time, so a worker that
crashes mid-send still uses up an attempt and a poison delivery cannot loop forever.

When recording the outcome, the update is conditioned on ``status = 'in_progress'`` and the
attempt number claimed. If the lease expired and another worker re-claimed the row, the stale
result is discarded (``webhook.lease_lost``) instead of overwriting newer state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

from ifl import __version__
from ifl.common.context import new_correlation_id, reset_correlation_id, set_correlation_id
from ifl.common.db import Database
from ifl.common.health import CheckResult
from ifl.common.logs import log_event
from ifl.common.webhook_signature import signed_headers
from ifl.webhooks.policy import decide

logger = logging.getLogger("ifl.webhooks.worker")

_CLAIM_SQL = """
UPDATE deliveries d
SET status = 'in_progress',
    attempts = d.attempts + 1,
    locked_until = now() + make_interval(secs => %(lease)s),
    updated_at = now()
FROM (
    SELECT id FROM deliveries
    WHERE (status = 'pending' AND next_attempt_at <= now())
       OR (status = 'in_progress' AND locked_until < now())
    ORDER BY next_attempt_at
    FOR UPDATE SKIP LOCKED
    LIMIT %(limit)s
) due, subscriptions s
WHERE d.id = due.id AND s.id = d.subscription_id
RETURNING d.id, d.event_id, d.event_type, d.payload, d.correlation_id, d.attempts,
          d.created_at, s.url
"""

_RECORD_SQL = """
UPDATE deliveries
SET status = %(status)s,
    next_attempt_at = now() + make_interval(secs => %(delay)s),
    locked_until = NULL,
    last_status_code = %(status_code)s,
    last_error = %(error)s,
    updated_at = now()
WHERE id = %(id)s AND status = 'in_progress' AND attempts = %(attempt)s
"""


class DeliveryWorker:
    def __init__(
        self,
        db: Database,
        http: httpx.AsyncClient,
        *,
        signing_secret: str,
        max_attempts: int,
        backoff_base_s: float,
        backoff_max_s: float,
        lease_s: float,
        poll_interval_s: float,
        batch_size: int,
    ) -> None:
        self.db = db
        self.http = http
        self.secret = signing_secret
        self.max_attempts = max_attempts
        self.base_s = backoff_base_s
        self.max_s = backoff_max_s
        self.lease_s = lease_s
        self.poll_interval_s = poll_interval_s
        self.batch_size = batch_size
        self.last_poll_ok: float | None = None
        self.last_poll_error: str | None = None
        self.sent = 0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="webhook-worker")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            claimed = 0
            try:
                claimed = await self.run_once()
                self.last_poll_ok = time.monotonic()
                self.last_poll_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_poll_error = type(exc).__name__
                log_event(
                    logger, "worker.poll_failed", logging.WARNING, exc_type=type(exc).__name__
                )
            if claimed == 0:
                await asyncio.sleep(self.poll_interval_s)

    async def run_once(self) -> int:
        if not self.db.migrated.is_set():
            return 0
        async with self.db.connection() as conn:
            cur = await conn.execute(_CLAIM_SQL, {"lease": self.lease_s, "limit": self.batch_size})
            rows = await cur.fetchall()
        results = await asyncio.gather(
            *(self._deliver(row) for row in rows), return_exceptions=True
        )
        for row, result in zip(rows, results, strict=True):
            if isinstance(result, Exception):
                # Typically the database went away while recording the outcome. The row stays
                # in_progress and is retried after its lease expires (at-least-once).
                log_event(
                    logger,
                    "webhook.record_failed",
                    logging.ERROR,
                    delivery_id=str(row[0]),
                    exc_type=type(result).__name__,
                )
        return len(rows)

    async def _deliver(self, row: tuple[Any, ...]) -> None:
        delivery_id, event_id, event_type, payload, correlation_id, attempt, created_at, url = row
        token = set_correlation_id(correlation_id or new_correlation_id())
        try:
            await self._attempt(
                delivery_id, event_id, event_type, payload, attempt, created_at, url
            )
        finally:
            reset_correlation_id(token)

    async def _attempt(
        self,
        delivery_id: uuid.UUID,
        event_id: uuid.UUID,
        event_type: str,
        payload: Any,
        attempt: int,
        created_at: datetime,
        url: str,
    ) -> None:
        body = json.dumps(
            {
                "id": str(event_id),
                "type": event_type,
                "created_at": created_at.isoformat(),
                "data": payload,
            },
            separators=(",", ":"),
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"ifl-webhooks/{__version__}",
            **signed_headers(self.secret, str(delivery_id), body),
        }
        started_at = datetime.now(tz=UTC)
        started = time.perf_counter()
        status_code: int | None = None
        error: str | None = None
        retry_after: str | None = None
        try:
            resp = await self.http.post(url, content=body, headers=headers)
            status_code = resp.status_code
            retry_after = resp.headers.get("Retry-After")
        except httpx.TimeoutException:
            error = "timeout"
        except httpx.TransportError as exc:
            error = type(exc).__name__
        duration_ms = int((time.perf_counter() - started) * 1000)

        decision = decide(
            status_code=status_code,
            error=error,
            attempt=attempt,
            max_attempts=self.max_attempts,
            base_s=self.base_s,
            max_s=self.max_s,
            retry_after=retry_after,
        )
        new_status = {"success": "succeeded", "retry": "pending", "dead": "dead"}[decision.outcome]
        async with self.db.connection() as conn, conn.transaction():
            cur = await conn.execute(
                _RECORD_SQL,
                {
                    "status": new_status,
                    "delay": decision.delay_s,
                    "status_code": status_code,
                    "error": decision.reason or None,
                    "id": delivery_id,
                    "attempt": attempt,
                },
            )
            if cur.rowcount == 0:
                log_event(
                    logger,
                    "webhook.lease_lost",
                    logging.WARNING,
                    delivery_id=str(delivery_id),
                    attempt=attempt,
                )
                return
            await conn.execute(
                "INSERT INTO delivery_attempts"
                " (delivery_id, attempt, started_at, duration_ms, status_code, error, outcome)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    delivery_id,
                    attempt,
                    started_at,
                    duration_ms,
                    status_code,
                    error,
                    decision.outcome,
                ),
            )
        self.sent += 1
        fields: dict[str, Any] = {
            "delivery_id": str(delivery_id),
            "event_type": event_type,
            "attempt": attempt,
            "status_code": status_code,
            "error": error,
            "duration_ms": duration_ms,
        }
        if decision.outcome == "success":
            log_event(logger, "webhook.delivered", **fields)
        elif decision.outcome == "retry":
            log_event(
                logger,
                "webhook.retry_scheduled",
                logging.WARNING,
                delay_s=round(decision.delay_s, 3),
                reason=decision.reason,
                **fields,
            )
        else:
            log_event(
                logger, "webhook.dead_lettered", logging.ERROR, reason=decision.reason, **fields
            )

    async def check(self) -> CheckResult:
        """Healthy if the last poll succeeded recently."""
        if self.last_poll_ok is None:
            return CheckResult(False, {"reason": self.last_poll_error or "not_started"})
        age = time.monotonic() - self.last_poll_ok
        stale_after = max(5.0, self.poll_interval_s * 5)
        if age > stale_after:
            return CheckResult(
                False,
                {"reason": self.last_poll_error or "stalled", "last_poll_age_s": round(age, 1)},
            )
        return CheckResult(True, {"last_poll_age_s": round(age, 2), "attempts_recorded": self.sent})
