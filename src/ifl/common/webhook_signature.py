"""Webhook request signing (sender) and verification (consumer).

Signed content is ``"{webhook_id}.{timestamp}.".encode() + body``. Binding the ID and timestamp
into the MAC means a captured request cannot be replayed under a new ID, and the timestamp
tolerance bounds how long a captured request stays valid. Headers::

    Webhook-Id: <delivery id, stable across retries>
    Webhook-Timestamp: <unix seconds>
    Webhook-Signature: v1=<hex HMAC-SHA256>
"""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping

ID_HEADER = "Webhook-Id"
TIMESTAMP_HEADER = "Webhook-Timestamp"
SIGNATURE_HEADER = "Webhook-Signature"
DEFAULT_TOLERANCE_S = 300


def sign(secret: str, webhook_id: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{webhook_id}.{timestamp}.".encode() + body, hashlib.sha256)
    return f"v1={mac.hexdigest()}"


def signed_headers(
    secret: str, webhook_id: str, body: bytes, now: int | None = None
) -> dict[str, str]:
    timestamp = int(time.time()) if now is None else now
    return {
        ID_HEADER: webhook_id,
        TIMESTAMP_HEADER: str(timestamp),
        SIGNATURE_HEADER: sign(secret, webhook_id, timestamp, body),
    }


def verify(
    secret: str,
    headers: Mapping[str, str],
    body: bytes,
    tolerance_s: int = DEFAULT_TOLERANCE_S,
    now: int | None = None,
) -> str | None:
    """Return ``None`` if the request is authentic, else a short reason string."""
    webhook_id = headers.get(ID_HEADER)
    raw_ts = headers.get(TIMESTAMP_HEADER)
    signature = headers.get(SIGNATURE_HEADER)
    if not webhook_id or not raw_ts or not signature:
        return "missing_headers"
    try:
        timestamp = int(raw_ts)
    except ValueError:
        return "bad_timestamp"
    current = int(time.time()) if now is None else now
    if abs(current - timestamp) > tolerance_s:
        return "timestamp_out_of_tolerance"
    expected = sign(secret, webhook_id, timestamp, body)
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        return "bad_signature"
    return None
