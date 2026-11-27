import random

import pytest

from ifl.webhooks.policy import backoff_delay, decide, parse_retry_after

POLICY = {"max_attempts": 5, "base_s": 1.0, "max_s": 30.0}


@pytest.mark.parametrize("status", [200, 201, 204])
def test_2xx_is_success(status: int) -> None:
    assert decide(status_code=status, error=None, attempt=1, **POLICY).outcome == "success"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 425, 429])
def test_transient_statuses_retry(status: int) -> None:
    d = decide(status_code=status, error=None, attempt=1, **POLICY)
    assert d.outcome == "retry"
    assert d.reason == f"http_{status}"


@pytest.mark.parametrize("status", [301, 400, 401, 404, 410, 422])
def test_permanent_statuses_dead_letter_immediately(status: int) -> None:
    d = decide(status_code=status, error=None, attempt=1, **POLICY)
    assert d.outcome == "dead"
    assert d.reason == f"permanent_http_{status}"


@pytest.mark.parametrize("error", ["timeout", "ConnectError", "RemoteProtocolError"])
def test_transport_errors_retry(error: str) -> None:
    assert decide(status_code=None, error=error, attempt=2, **POLICY).outcome == "retry"


def test_last_attempt_dead_letters() -> None:
    d = decide(status_code=503, error=None, attempt=5, **POLICY)
    assert d.outcome == "dead"
    assert d.reason == "max_attempts_exhausted:http_503"


def test_backoff_grows_and_is_capped() -> None:
    rng = random.Random(7)
    for attempt, step in [(1, 1.0), (2, 2.0), (3, 4.0), (4, 8.0), (10, 30.0)]:
        for _ in range(50):
            delay = backoff_delay(attempt, 1.0, 30.0, rng=rng)
            assert step / 2 <= delay <= step


def test_retry_after_raises_but_never_lowers_or_exceeds_cap() -> None:
    rng = random.Random(1)
    assert backoff_delay(1, 1.0, 30.0, retry_after_s=10, rng=rng) == 10
    assert backoff_delay(1, 1.0, 30.0, retry_after_s=999, rng=rng) == 30
    assert 2.0 <= backoff_delay(3, 1.0, 30.0, retry_after_s=0, rng=rng) <= 4.0


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [("7", 7.0), (" 0 ", 0.0), ("-3", None), ("Wed, 21 Oct 2026 07:28:00 GMT", None), (None, None)],
)
def test_parse_retry_after(raw: str | None, parsed: float | None) -> None:
    assert parse_retry_after(raw) == parsed
