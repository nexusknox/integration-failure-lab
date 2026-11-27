"""Receiver as a real process: signature checks and configured failure modes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from ifl.common.webhook_signature import signed_headers
from tests.support.services import HTTP as http
from tests.support.services import ServiceProcess

pytestmark = pytest.mark.integration

SECRET = "receiver-test-secret-0123"


def _start(log_dir: Path, **env: str) -> ServiceProcess:
    return ServiceProcess("receiver", {"RECEIVER_SIGNING_SECRET": SECRET, **env}, log_dir).start()


def _send(svc: ServiceProcess, webhook_id: str, secret: str = SECRET, **kw: float) -> int:
    body = json.dumps({"id": "evt-" + webhook_id, "type": "user.created", "data": {}}).encode()
    headers = {"Content-Type": "application/json", **signed_headers(secret, webhook_id, body)}
    return http.post(f"{svc.url}/webhooks", content=body, headers=headers, **kw).status_code


def _received(svc: ServiceProcess) -> dict[str, object]:
    return dict(http.get(f"{svc.url}/webhooks/received").json())


def test_rejects_bad_signature(service_logs: Path) -> None:
    svc = _start(service_logs)
    try:
        assert _send(svc, "w1", secret="wrong-secret-0123456") == 401
        assert _received(svc) == {"requests": 0, "processed": []}
    finally:
        svc.stop()


def test_fails_first_n_with_retry_after(service_logs: Path) -> None:
    svc = _start(
        service_logs,
        RECEIVER_FAIL_FIRST_N="2",
        RECEIVER_FAIL_STATUS="503",
        RECEIVER_RETRY_AFTER_SECONDS="7",
    )
    try:
        body = b'{"id":"e","type":"t","data":{}}'
        resp = http.post(
            f"{svc.url}/webhooks", content=body, headers=signed_headers(SECRET, "w1", body)
        )
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "7"
        assert _send(svc, "w1") == 503
        assert _send(svc, "w1") == 200
        assert len(_received(svc)["processed"]) == 1  # type: ignore[arg-type]
    finally:
        svc.stop()


@pytest.mark.parametrize(("idempotent", "expected_processed"), [("false", 2), ("true", 1)])
def test_duplicate_handling(service_logs: Path, idempotent: str, expected_processed: int) -> None:
    svc = _start(service_logs, RECEIVER_IDEMPOTENT=idempotent)
    try:
        assert _send(svc, "same-id") == 200
        assert _send(svc, "same-id") == 200
        assert len(_received(svc)["processed"]) == expected_processed  # type: ignore[arg-type]
    finally:
        svc.stop()


def test_slow_ack_processes_before_responding(service_logs: Path) -> None:
    svc = _start(service_logs, RECEIVER_PROCESS_DELAY_MS="1500")
    try:
        started = time.monotonic()
        with pytest.raises(Exception, match="timed out"):
            _send(svc, "slow", timeout=0.3)
        assert time.monotonic() - started < 1.0
        # The sender gave up, but the consumer already did the work.
        assert len(_received(svc)["processed"]) == 1  # type: ignore[arg-type]
    finally:
        svc.stop()
