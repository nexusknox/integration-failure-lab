"""Webhooks service delivering to a real receiver process."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from ifl.common.settings import ConfigError, load_settings
from ifl.webhooks.app import Settings as WebhookSettings
from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.webhooks import (
    attempt_gaps,
    make_stack,
    publish,
    received,
    wait_for_delivery,
)

pytestmark = pytest.mark.integration


def test_user_creation_reaches_subscriber_with_same_correlation_id(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(
        postgres, service_logs, services=("auth", "receiver", "webhooks", "users", "gateway")
    )
    try:
        token = stack.login()
        resp = http.post(
            f"{stack.gateway}/api/users",
            json={"email": "hook@example.com", "full_name": "Hook Target"},
            headers={"Authorization": f"Bearer {token}", "X-Correlation-ID": "trace-webhook-1"},
        )
        assert resp.status_code == 201
        delivery = wait_for_delivery(stack, "succeeded")
        assert delivery["attempts"] == 1
        assert delivery["correlation_id"] == "trace-webhook-1"
        processed = received(stack)["processed"]
        assert len(processed) == 1
        assert processed[0]["data"]["email"] == "hook@example.com"
        assert processed[0]["webhook_id"] == delivery["id"]
        # The trace spans the API request and the background delivery.
        assert processed[0]["correlation_id"] == "trace-webhook-1"
    finally:
        stack.stop()


def test_transient_failures_are_retried_with_backoff(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(postgres, service_logs, receiver={"RECEIVER_FAIL_FIRST_N": "2"})
    try:
        publish(stack)
        delivery = wait_for_delivery(stack, "succeeded")
        assert [a["outcome"] for a in delivery["history"]] == ["retry", "retry", "success"]
        assert [a["status_code"] for a in delivery["history"]] == [500, 500, 200]
        # base 0.2 s: attempt 1 waits 0.1-0.2 s, attempt 2 waits 0.2-0.4 s.
        gaps = attempt_gaps(delivery["history"])
        assert gaps[0] >= 0.1 and gaps[1] >= 0.2
        assert len(stack["webhooks"].find_logs("webhook.retry_scheduled")) == 2
    finally:
        stack.stop()


def test_retry_after_is_honoured(postgres: PostgresCluster, service_logs: Path) -> None:
    stack = make_stack(
        postgres,
        service_logs,
        receiver={
            "RECEIVER_FAIL_FIRST_N": "1",
            "RECEIVER_FAIL_STATUS": "503",
            "RECEIVER_RETRY_AFTER_SECONDS": "1",
        },
    )
    try:
        publish(stack)
        delivery = wait_for_delivery(stack, "succeeded")
        # Without Retry-After the first backoff would be at most 0.2 s.
        assert attempt_gaps(delivery["history"])[0] >= 0.95
    finally:
        stack.stop()


def test_permanent_failure_dead_letters_without_retrying(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(
        postgres,
        service_logs,
        receiver={"RECEIVER_FAIL_FIRST_N": "100", "RECEIVER_FAIL_STATUS": "410"},
    )
    try:
        publish(stack)
        delivery = wait_for_delivery(stack, "dead")
        assert delivery["attempts"] == 1
        assert delivery["last_error"] == "permanent_http_410"
        assert received(stack)["requests"] == 1
    finally:
        stack.stop()


def test_exhausted_retries_dead_letter_and_redrive_sends_once_more(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(
        postgres,
        service_logs,
        receiver={"RECEIVER_FAIL_FIRST_N": "3"},
        webhooks={"WEBHOOKS_MAX_ATTEMPTS": "3"},
    )
    try:
        publish(stack)
        dead = wait_for_delivery(stack, "dead")
        assert dead["attempts"] == 3
        assert dead["last_error"] == "max_attempts_exhausted:http_500"
        assert stack["webhooks"].find_logs("webhook.dead_lettered")

        # The receiver now succeeds (it only fails its first 3 requests): redrive.
        resp = http.post(f"{stack['webhooks'].url}/deliveries/{dead['id']}/redrive")
        assert resp.status_code == 200
        done = wait_for_delivery(stack, "succeeded")
        assert [a["attempt"] for a in done["history"]] == [1, 2, 3, 4]
        assert len(received(stack)["processed"]) == 1

        again = http.post(f"{stack['webhooks'].url}/deliveries/{dead['id']}/redrive")
        assert again.status_code == 409
    finally:
        stack.stop()


def test_publishing_with_an_event_id_is_idempotent(
    postgres: PostgresCluster, service_logs: Path
) -> None:
    stack = make_stack(postgres, service_logs)
    try:
        event_id = str(uuid.uuid4())
        assert publish(stack, event_id)["deliveries_created"] == 1
        assert publish(stack, event_id)["deliveries_created"] == 0
        wait_for_delivery(stack, "succeeded")
        assert len(received(stack)["processed"]) == 1
    finally:
        stack.stop()


def test_lease_shorter_than_delivery_timeout_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEBHOOKS_DATABASE_URL", "postgresql://x@db/w")
    monkeypatch.setenv("WEBHOOKS_SIGNING_SECRET", "s" * 16)
    monkeypatch.setenv("WEBHOOKS_DELIVERY_TIMEOUT_SECONDS", "10")
    monkeypatch.setenv("WEBHOOKS_LEASE_SECONDS", "5")
    with pytest.raises(ConfigError) as info:
        load_settings(WebhookSettings, "webhooks")
    assert "WEBHOOKS_LEASE_SECONDS must exceed" in info.value.problems[0]["message"]
