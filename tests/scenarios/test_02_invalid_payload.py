"""Scenario 02: clients send payloads the users API no longer accepts.

See scenarios/02-invalid-payload/README.md.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.support.postgres import PostgresCluster
from tests.support.services import HTTP as http
from tests.support.stack import Stack

pytestmark = [pytest.mark.integration, pytest.mark.scenario]


@pytest.fixture(scope="module")
def stack(postgres: PostgresCluster, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stack]:
    s = Stack(postgres, tmp_path_factory.mktemp("s02")).start()
    yield s
    s.stop()


@pytest.fixture(scope="module")
def auth_header(stack: Stack) -> dict[str, str]:
    return {"Authorization": f"Bearer {stack.login()}"}


def _post(stack: Stack, auth: dict[str, str], cid: str, **kw: Any) -> Any:
    return http.post(
        f"{stack.gateway}/api/users",
        headers={**auth, "X-Correlation-ID": cid, **kw.pop("headers", {})},
        **kw,
    )


def _details(resp: Any) -> set[tuple[tuple[Any, ...], str]]:
    return {(tuple(d["loc"]), d["type"]) for d in resp.json()["error"]["details"]}


def test_reproduce_v1_payload_is_rejected_with_field_level_errors(
    stack: Stack, auth_header: dict[str, str]
) -> None:
    resp = _post(stack, auth_header, "s02-v1", json={"email": "not-an-email", "name": "Old Client"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"
    assert _details(resp) == {
        (("body", "email"), "value_error"),
        (("body", "full_name"), "missing"),
        (("body", "name"), "extra_forbidden"),
    }
    # The gateway relayed the upstream 422; it did not turn it into a 502.
    trace = stack.logs_with_correlation_id("s02-v1")
    assert not [r for r in trace["gateway"] if r.get("event") == "gateway.upstream_error"]
    users_access = [r for r in trace["users"] if r.get("event") == "http.request"]
    assert users_access and users_access[0]["status"] == 422


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"data": {"email": "a@example.com", "full_name": "Form Encoded"}},
            {(("body",), "model_attributes_type")},
        ),
        (
            {
                "content": b'{"email": "a@example.com", "full_na',
                "headers": {"Content-Type": "application/json"},
            },
            {(("body", 27), "json_invalid")},
        ),
        (
            {"json": {"email": "a@example.com", "full_name": 42}},
            {(("body", "full_name"), "string_type")},
        ),
        ({"json": [{"email": "a@example.com"}]}, {(("body",), "model_attributes_type")}),
    ],
    ids=["form-encoded", "truncated-json", "wrong-type", "array-not-object"],
)
def test_reproduce_other_malformed_requests(
    stack: Stack,
    auth_header: dict[str, str],
    kwargs: dict[str, Any],
    expected: set[tuple[tuple[Any, ...], str]],
) -> None:
    resp = _post(stack, auth_header, "s02-malformed", **kwargs)
    assert resp.status_code == 422
    assert _details(resp) == expected


def test_fix_v2_payload_is_accepted(stack: Stack, auth_header: dict[str, str]) -> None:
    resp = _post(
        stack,
        auth_header,
        "s02-v2",
        json={"email": "new.client@example.com", "full_name": "New Client"},
    )
    assert resp.status_code == 201
    assert resp.json()["full_name"] == "New Client"


def test_regression_error_details_never_echo_submitted_values(
    stack: Stack, auth_header: dict[str, str]
) -> None:
    secretish = "tok_live_9f8e7d6c5b4a"
    resp = _post(
        stack,
        auth_header,
        "s02-echo",
        json={"email": secretish, "full_name": "X", "api_key": secretish},
    )
    assert resp.status_code == 422
    assert secretish not in resp.text
    assert secretish not in stack["users"].log_text()
    assert secretish not in stack["gateway"].log_text()
