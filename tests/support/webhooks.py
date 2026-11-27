"""Helpers for tests that drive the webhooks service and the receiver."""

from __future__ import annotations

import itertools
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.stack import Stack


def make_stack(
    postgres: PostgresCluster,
    log_dir: Path,
    receiver: Mapping[str, str] | None = None,
    webhooks: Mapping[str, str] | None = None,
    services: tuple[str, ...] = ("receiver", "webhooks"),
) -> Stack:
    stack = Stack(
        postgres,
        log_dir,
        services=services,
        overrides={"receiver": dict(receiver or {}), "webhooks": dict(webhooks or {})},
    ).start()
    resp = http.post(
        f"{stack['webhooks'].url}/subscriptions",
        json={"url": f"{stack['receiver'].url}/webhooks", "event_types": ["user.created"]},
    )
    assert resp.status_code == 201, resp.text
    return stack


def publish(stack: Stack, event_id: str | None = None, **headers: str) -> dict[str, Any]:
    body: dict[str, Any] = {"type": "user.created", "data": {"email": "x@example.com"}}
    if event_id:
        body["id"] = event_id
    resp = http.post(f"{stack['webhooks'].url}/events", json=body, headers=headers)
    assert resp.status_code == 202, resp.text
    return dict(resp.json())


def wait_for_delivery(stack: Stack, status: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    items: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        items = http.get(f"{stack['webhooks'].url}/deliveries").json()["items"]
        if items and items[0]["status"] == status:
            detail = http.get(f"{stack['webhooks'].url}/deliveries/{items[0]['id']}").json()
            return dict(detail)
        time.sleep(0.2)
    raise AssertionError(f"no delivery reached {status!r}: {items}")


def received(stack: Stack) -> dict[str, Any]:
    return dict(http.get(f"{stack['receiver'].url}/webhooks/received").json())


def attempt_gaps(history: list[dict[str, Any]]) -> list[float]:
    times = [datetime.fromisoformat(a["started_at"]) for a in history]
    return [(b - a).total_seconds() for a, b in itertools.pairwise(times)]
