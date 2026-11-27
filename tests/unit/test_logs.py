import json
import logging

import pytest

from ifl.common.context import reset_correlation_id, set_correlation_id
from ifl.common.logs import REDACTED, JsonFormatter, log_event, redact


def _format(record_fields: dict[str, object], message: str = "thing.happened") -> dict[str, object]:
    formatter = JsonFormatter("auth")
    record = logging.LogRecord("ifl.test", logging.INFO, __file__, 1, message, None, None)
    record.fields = record_fields
    return json.loads(formatter.format(record))


def test_record_has_envelope_keys_and_fields() -> None:
    out = _format({"user_id": "u1", "attempt": 2})
    assert out["service"] == "auth"
    assert out["level"] == "info"
    assert out["event"] == "thing.happened"
    assert out["user_id"] == "u1"
    assert out["attempt"] == 2
    assert "correlation_id" not in out


def test_correlation_id_from_context_is_included() -> None:
    token = set_correlation_id("abc-123")
    try:
        out = _format({})
    finally:
        reset_correlation_id(token)
    assert out["correlation_id"] == "abc-123"


def test_fields_cannot_overwrite_envelope_keys() -> None:
    out = _format({"service": "evil", "event": "forged"})
    assert out["service"] == "auth"
    assert out["event"] == "thing.happened"


@pytest.mark.parametrize(
    "key",
    ["password", "access_token", "Authorization", "signing_secret", "token_pepper", "api_key"],
)
def test_sensitive_keys_are_redacted(key: str) -> None:
    out = _format({key: "s3cr3t-value"})
    assert out[key] == REDACTED
    assert "s3cr3t-value" not in json.dumps(out)


def test_redaction_is_recursive() -> None:
    assert redact({"outer": {"password": "x", "ok": [{"token": "y", "n": 1}]}}) == {
        "outer": {"password": REDACTED, "ok": [{"token": REDACTED, "n": 1}]}
    }


def test_log_event_emits_one_json_line(capsys: pytest.CaptureFixture[str]) -> None:
    logger = logging.getLogger("ifl.test.emit")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter("users"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        log_event(logger, "user.created", user_id="42")
    finally:
        logger.removeHandler(handler)
    lines = capsys.readouterr().err.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["user_id"] == "42"


def test_datetimes_are_iso_8601() -> None:
    from datetime import UTC, datetime

    out = _format({"expires_at": datetime(2026, 11, 27, 8, 0, tzinfo=UTC)})
    assert out["expires_at"] == "2026-11-27T08:00:00+00:00"
