"""Reference client for the gateway: the fix for the expired-credentials scenario.

What it does that a naive client does not:

1. Refreshes proactively when the token is within ``refresh_margin_s`` of its expiry, using
   ``expires_in`` from the token response measured on the client's own monotonic clock (so
   wall-clock differences between client and server do not matter).
2. If a request still gets ``401 token_expired`` (for example the server's clock is ahead,
   or the token was issued long before), it logs in again and retries that request once.
3. It never retries on ``invalid_token`` or ``missing_credentials``: re-sending bad
   credentials cannot succeed and would hide a real problem such as a revoked token.
"""

from __future__ import annotations

import time
from typing import Any

import httpx


class AuthenticationError(RuntimeError):
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"authentication failed: {response.status_code} {response.text}")


class GatewayClient:
    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        refresh_margin_s: float = 5.0,
        timeout_s: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            trust_env=False,
            transport=transport,
        )
        self._username = username
        self._password = password
        self._margin = refresh_margin_s
        self._token: str | None = None
        self._expires_at_monotonic = 0.0
        self.logins = 0  # observable for tests and debugging

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GatewayClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def login(self) -> None:
        sent_at = time.monotonic()
        resp = self._http.post(
            "/api/auth/token", json={"username": self._username, "password": self._password}
        )
        if resp.status_code != 200:
            raise AuthenticationError(resp)
        body = resp.json()
        self._token = str(body["access_token"])
        # Count from when the request was sent: errs on the side of refreshing early.
        self._expires_at_monotonic = sent_at + float(body["expires_in"])
        self.logins += 1

    def _token_is_fresh(self) -> bool:
        return (
            self._token is not None and time.monotonic() < self._expires_at_monotonic - self._margin
        )

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self._token_is_fresh():
            self.login()
        resp = self._send(method, path, **kwargs)
        if resp.status_code == 401 and _error_code(resp) == "token_expired":
            self.login()
            resp = self._send(method, path, **kwargs)
        return resp

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", None) or {})
        headers["Authorization"] = f"Bearer {self._token}"
        return self._http.request(method, path, headers=headers, **kwargs)


def _error_code(resp: httpx.Response) -> str | None:
    try:
        code = resp.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, str) else None
