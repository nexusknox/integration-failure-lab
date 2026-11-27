"""Reference client logic against an in-process fake gateway (no network).

The real end-to-end behaviour is covered by scenarios/01; these tests pin down the retry rules
precisely, including cases that are awkward to stage with real processes.
"""

from __future__ import annotations

import json

import httpx
import pytest

from ifl.client import AuthenticationError, GatewayClient


class FakeGateway:
    def __init__(self, expires_in: int = 900, reject_with: str | None = None) -> None:
        self.expires_in = expires_in
        self.reject_with = reject_with  # error code returned once for the first API call
        self.issued: list[str] = []
        self.api_calls: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/token":
            creds = json.loads(request.content)
            if creds["password"] != "right":
                return httpx.Response(401, json={"error": {"code": "invalid_credentials"}})
            token = f"t{len(self.issued) + 1}"
            self.issued.append(token)
            return httpx.Response(200, json={"access_token": token, "expires_in": self.expires_in})
        self.api_calls.append(request.headers.get("Authorization"))
        if self.reject_with and len(self.api_calls) == 1:
            return httpx.Response(401, json={"error": {"code": self.reject_with}})
        return httpx.Response(200, json={"items": []})


def _client(fake: FakeGateway, password: str = "right", margin: float = 5.0) -> GatewayClient:
    return GatewayClient(
        "http://gw",
        "u",
        password,
        refresh_margin_s=margin,
        transport=httpx.MockTransport(fake.handler),
    )


def test_logs_in_lazily_and_reuses_token() -> None:
    fake = FakeGateway()
    with _client(fake) as client:
        assert client.request("GET", "/api/users").status_code == 200
        assert client.request("GET", "/api/users").status_code == 200
    assert fake.issued == ["t1"]
    assert fake.api_calls == ["Bearer t1", "Bearer t1"]


def test_token_expired_triggers_one_relogin_and_retry() -> None:
    fake = FakeGateway(reject_with="token_expired")
    with _client(fake) as client:
        assert client.request("GET", "/api/users").status_code == 200
    assert fake.issued == ["t1", "t2"]
    assert fake.api_calls == ["Bearer t1", "Bearer t2"]


@pytest.mark.parametrize("code", ["invalid_token", "missing_credentials"])
def test_other_401s_are_not_retried(code: str) -> None:
    fake = FakeGateway(reject_with=code)
    with _client(fake) as client:
        assert client.request("GET", "/api/users").status_code == 401
    assert fake.issued == ["t1"]
    assert len(fake.api_calls) == 1


def test_refreshes_proactively_inside_margin() -> None:
    fake = FakeGateway(expires_in=3)
    with _client(fake, margin=5.0) as client:
        client.request("GET", "/api/users")
        client.request("GET", "/api/users")
    # A 3 s token is always inside a 5 s margin, so each request gets a fresh one.
    assert fake.issued == ["t1", "t2"]


def test_bad_credentials_raise() -> None:
    with _client(FakeGateway(), password="wrong") as client, pytest.raises(AuthenticationError):
        client.request("GET", "/api/users")
