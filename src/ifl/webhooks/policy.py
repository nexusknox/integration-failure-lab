"""Retry policy: pure functions, unit-tested without a network or database.

Classification of one attempt:

- 2xx: success.
- No response (timeout, refused, reset), 408, 425, 429 or 5xx: retryable.
- Any other status (3xx, other 4xx): permanent. Retrying a 400 or 410 cannot succeed and only
  adds load, so the delivery goes straight to ``dead``.

Backoff is capped exponential with "equal jitter": half the exponential step is fixed, half is
random. A positive ``Retry-After`` raises the delay (never lowers it), still capped at the max.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal

Outcome = Literal["success", "retry", "dead"]

_RETRYABLE_STATUS = {408, 425, 429}


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    delay_s: float = 0.0
    reason: str = ""


def parse_retry_after(value: str | None) -> float | None:
    """Delta-seconds only; HTTP-date values are ignored rather than guessed at."""
    if value is None:
        return None
    try:
        seconds = int(value.strip())
    except ValueError:
        return None
    return float(seconds) if seconds >= 0 else None


def backoff_delay(
    attempt: int,
    base_s: float,
    max_s: float,
    retry_after_s: float | None = None,
    rng: random.Random | None = None,
) -> float:
    step = min(max_s, base_s * (2 ** (attempt - 1)))
    delay = (rng or random).uniform(step / 2, step)
    if retry_after_s is not None:
        delay = max(delay, min(retry_after_s, max_s))
    return delay


def decide(
    *,
    status_code: int | None,
    error: str | None,
    attempt: int,
    max_attempts: int,
    base_s: float,
    max_s: float,
    retry_after: str | None = None,
    rng: random.Random | None = None,
) -> Decision:
    if status_code is not None and 200 <= status_code < 300:
        return Decision("success")
    if error is not None:
        reason = error
    elif status_code is not None and (status_code >= 500 or status_code in _RETRYABLE_STATUS):
        reason = f"http_{status_code}"
    else:
        return Decision("dead", reason=f"permanent_http_{status_code}")
    if attempt >= max_attempts:
        return Decision("dead", reason=f"max_attempts_exhausted:{reason}")
    delay = backoff_delay(attempt, base_s, max_s, parse_retry_after(retry_after), rng)
    return Decision("retry", delay_s=delay, reason=reason)
