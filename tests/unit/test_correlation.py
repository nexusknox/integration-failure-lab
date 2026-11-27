import asyncio
import json
import logging

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from ifl.common.context import CORRELATION_HEADER, get_correlation_id, set_correlation_id
from ifl.common.correlation import CorrelationIdMiddleware, propagate_correlation_id
from ifl.common.errors import ServiceError, install_error_handlers
from ifl.common.logs import JsonFormatter


class Item(BaseModel):
    name: str
    password: str


def _app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.add_middleware(CorrelationIdMiddleware)

    @app.get("/echo")
    async def echo() -> dict[str, str | None]:
        return {"seen": get_correlation_id()}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("unexpected")

    @app.get("/conflict")
    async def conflict() -> None:
        raise ServiceError(409, "email_taken", "Email already registered")

    @app.post("/items")
    async def items(item: Item) -> dict[str, str]:
        return {"name": item.name}

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app(), raise_server_exceptions=False)


def test_generates_id_when_absent_and_endpoint_sees_it(client: TestClient) -> None:
    resp = client.get("/echo")
    cid = resp.headers[CORRELATION_HEADER]
    assert len(cid) == 32
    assert resp.json()["seen"] == cid


def test_valid_incoming_id_is_kept(client: TestClient) -> None:
    resp = client.get("/echo", headers={CORRELATION_HEADER: "req-2026.11_27"})
    assert resp.headers[CORRELATION_HEADER] == "req-2026.11_27"
    assert resp.json()["seen"] == "req-2026.11_27"


@pytest.mark.parametrize("bad", ["has space", "x" * 129, 'quote"inject', "semi;colon"])
def test_unsafe_incoming_id_is_replaced(client: TestClient, bad: str) -> None:
    resp = client.get("/echo", headers={CORRELATION_HEADER: bad})
    assert resp.headers[CORRELATION_HEADER] != bad
    assert resp.json()["seen"] == resp.headers[CORRELATION_HEADER]


def test_unhandled_exception_returns_envelope_with_correlation_id(client: TestClient) -> None:
    resp = client.get("/boom", headers={CORRELATION_HEADER: "crash-1"})
    assert resp.status_code == 500
    assert resp.headers[CORRELATION_HEADER] == "crash-1"
    assert resp.json() == {
        "error": {
            "code": "internal_error",
            "message": "Internal server error",
            "correlation_id": "crash-1",
        }
    }


def test_service_error_uses_envelope(client: TestClient) -> None:
    resp = client.get("/conflict", headers={CORRELATION_HEADER: "c-9"})
    assert resp.status_code == 409
    assert resp.json()["error"] == {
        "code": "email_taken",
        "message": "Email already registered",
        "correlation_id": "c-9",
    }


def test_validation_errors_do_not_echo_input(client: TestClient) -> None:
    resp = client.post("/items", json={"name": 5, "password": ["hunter2-secret"]})
    assert resp.status_code == 422
    body = resp.json()["error"]
    assert body["code"] == "validation_error"
    assert {tuple(d["loc"]) for d in body["details"]} == {("body", "name"), ("body", "password")}
    assert "hunter2-secret" not in resp.text


def test_unknown_route_uses_envelope(client: TestClient) -> None:
    resp = client.get("/nope")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


def test_access_log_carries_correlation_id(
    client: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = logging.getLogger("ifl.access")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter("test"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        client.get("/echo", headers={CORRELATION_HEADER: "trace-me"})
    finally:
        logger.removeHandler(handler)
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    access = [r for r in records if r["event"] == "http.request"]
    assert access and access[-1]["correlation_id"] == "trace-me"
    assert access[-1]["status"] == 200
    assert access[-1]["path"] == "/echo"


def test_outbound_hook_forwards_current_id() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(CORRELATION_HEADER))
        return httpx.Response(200)

    async def run() -> None:
        set_correlation_id("outbound-7")
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            event_hooks={"request": [propagate_correlation_id]},
        ) as http:
            await http.get("http://upstream/x")
            await http.get("http://upstream/y", headers={CORRELATION_HEADER: "explicit"})

    asyncio.run(run())
    assert seen == ["outbound-7", "explicit"]
