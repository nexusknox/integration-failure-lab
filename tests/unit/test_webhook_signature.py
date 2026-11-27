import pytest

from ifl.common.webhook_signature import (
    ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    signed_headers,
    verify,
)

SECRET = "unit-test-signing-secret"
BODY = b'{"id":"e1","type":"user.created"}'
NOW = 1_800_000_000


def test_round_trip() -> None:
    headers = signed_headers(SECRET, "wh-1", BODY, now=NOW)
    assert verify(SECRET, headers, BODY, now=NOW) is None


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda h, b: (h, b + b" "), "bad_signature"),
        (lambda h, b: ({**h, ID_HEADER: "wh-2"}, b), "bad_signature"),
        (lambda h, b: ({**h, SIGNATURE_HEADER: "v1=00"}, b), "bad_signature"),
        (lambda h, b: ({k: v for k, v in h.items() if k != ID_HEADER}, b), "missing_headers"),
        (lambda h, b: ({**h, TIMESTAMP_HEADER: "soon"}, b), "bad_timestamp"),
    ],
)
def test_tampering_is_detected(mutate: object, reason: str) -> None:
    headers, body = mutate(signed_headers(SECRET, "wh-1", BODY, now=NOW), BODY)  # type: ignore[operator]
    assert verify(SECRET, headers, body, now=NOW) == reason


def test_wrong_secret_fails() -> None:
    headers = signed_headers("another-secret-entirely", "wh-1", BODY, now=NOW)
    assert verify(SECRET, headers, BODY, now=NOW) == "bad_signature"


def test_replay_outside_tolerance_is_rejected() -> None:
    headers = signed_headers(SECRET, "wh-1", BODY, now=NOW)
    assert verify(SECRET, headers, BODY, now=NOW + 301) == "timestamp_out_of_tolerance"
    assert verify(SECRET, headers, BODY, now=NOW + 299) is None
