"""Scenario 04: webhook retries turn into duplicate processing at the consumer.

See scenarios/04-webhook-retries/README.md.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.webhooks import make_stack, publish, received, wait_for_delivery

pytestmark = [pytest.mark.integration, pytest.mark.scenario]

# The consumer does its work, then takes 1.5 s to acknowledge; the sender gives up after 1 s.
SLOW_ACK = {"RECEIVER_PROCESS_DELAY_MS": "1500"}
SENDER = {"WEBHOOKS_DELIVERY_TIMEOUT_SECONDS": "1.0", "WEBHOOKS_MAX_ATTEMPTS": "3"}


def test_reproduce_naive_consumer_processes_one_event_three_times(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(
        postgres,
        service_logs,
        receiver={**SLOW_ACK, "RECEIVER_IDEMPOTENT": "false"},
        webhooks=SENDER,
    )
    try:
        publish(stack, **{"X-Correlation-ID": "s04-dup"})
        delivery = wait_for_delivery(stack, "dead", timeout=30)

        # Sender's view: every attempt timed out, so it believes the event was never delivered.
        assert [a["error"] for a in delivery["history"]] == ["timeout", "timeout", "timeout"]
        assert delivery["last_error"] == "max_attempts_exhausted:timeout"

        # Consumer's view: it processed the same event three times.
        processed = received(stack)["processed"]
        assert len(processed) == 3
        assert {p["webhook_id"] for p in processed} == {delivery["id"]}
        assert {p["correlation_id"] for p in processed} == {"s04-dup"}
    finally:
        stack.stop()


def test_fix_idempotent_consumer_processes_once_and_delivery_succeeds(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(
        postgres,
        service_logs,
        receiver={**SLOW_ACK, "RECEIVER_IDEMPOTENT": "true"},
        webhooks=SENDER,
    )
    try:
        publish(stack)
        delivery = wait_for_delivery(stack, "succeeded", timeout=30)
        assert [a["outcome"] for a in delivery["history"]] == ["retry", "success"]
        assert delivery["history"][0]["error"] == "timeout"
        assert len(received(stack)["processed"]) == 1
        assert stack["receiver"].find_logs("webhook.duplicate_ignored", webhook_id=delivery["id"])
    finally:
        stack.stop()


def test_regression_crashed_worker_delivery_is_recovered_after_lease(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    """SIGKILL the webhooks service mid-request; a restarted one redelivers after the lease."""
    stack = make_stack(
        postgres,
        service_logs,
        receiver={"RECEIVER_PROCESS_DELAY_MS": "800", "RECEIVER_IDEMPOTENT": "true"},
        webhooks={
            "WEBHOOKS_DELIVERY_TIMEOUT_SECONDS": "1.0",
            "WEBHOOKS_LEASE_SECONDS": "2.0",
        },
    )
    try:
        publish(stack)
        deadline = time.monotonic() + 10
        while not received(stack)["processed"]:
            assert time.monotonic() < deadline, "first attempt never reached the receiver"
            time.sleep(0.05)
        stack["webhooks"].kill()  # crash while the receiver is still acknowledging

        stack["webhooks"].start()
        stack["webhooks"].wait_ready()
        delivery = wait_for_delivery(stack, "succeeded", timeout=20)

        # Attempt 1 was claimed (counted) but never recorded: the worker died. Attempt 2 is
        # the redelivery after the lease expired.
        assert delivery["attempts"] == 2
        assert [a["attempt"] for a in delivery["history"]] == [2]
        assert len(received(stack)["processed"]) == 1
    finally:
        stack.stop()


def _attempts_table(delivery: dict[str, Any]) -> list[tuple[int, Any, Any, str]]:
    return [(a["attempt"], a["status_code"], a["error"], a["outcome"]) for a in delivery["history"]]


def test_investigation_tools_show_attempt_history(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(postgres, service_logs, receiver={"RECEIVER_FAIL_FIRST_N": "1"})
    try:
        publish(stack)
        delivery = wait_for_delivery(stack, "succeeded")
        assert _attempts_table(delivery) == [(1, 500, None, "retry"), (2, 200, None, "success")]
        dead = http.get(f"{stack['webhooks'].url}/deliveries", params={"status": "dead"})
        assert dead.json()["items"] == []
    finally:
        stack.stop()
