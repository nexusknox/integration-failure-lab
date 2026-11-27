import json

import pytest
from fastapi.testclient import TestClient
from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict

from ifl.common.app import build_app, load_settings_or_exit
from ifl.common.health import CheckResult
from ifl.common.settings import (
    EX_CONFIG,
    BaseServiceSettings,
    ConfigError,
    load_settings,
    redact_dsn,
    redacted_config,
)


class DemoSettings(BaseServiceSettings):
    model_config = SettingsConfigDict(env_prefix="DEMO_", extra="ignore", frozen=True)

    database_url: SecretStr
    signing_secret: SecretStr = Field(min_length=16)
    timeout_seconds: float = Field(default=5.0, gt=0)


@pytest.fixture
def demo_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_DATABASE_URL", "postgresql://svc:pa55word@db:5432/demo")
    monkeypatch.setenv("DEMO_SIGNING_SECRET", "0123456789abcdef-secret")
    monkeypatch.setenv("DEMO_DIAGNOSTICS_TOKEN", "diag-token")


def test_missing_variables_are_named_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_SIGNING_SECRET", "short-but-secret")
    monkeypatch.setenv("DEMO_TIMEOUT_SECONDS", "-1")
    monkeypatch.delenv("DEMO_DATABASE_URL", raising=False)
    with pytest.raises(ConfigError) as info:
        load_settings(DemoSettings, "demo")
    problems = {p["variable"]: p["problem"] for p in info.value.problems}
    assert problems == {
        "DEMO_DATABASE_URL": "missing",
        "DEMO_TIMEOUT_SECONDS": "greater_than",
    }
    assert "short-but-secret" not in json.dumps(info.value.problems)


def test_too_short_secret_reported_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_DATABASE_URL", "postgresql://x@db/demo")
    monkeypatch.setenv("DEMO_SIGNING_SECRET", "tiny-s3cret")
    with pytest.raises(ConfigError) as info:
        load_settings(DemoSettings, "demo")
    assert info.value.problems[0]["variable"] == "DEMO_SIGNING_SECRET"
    assert info.value.problems[0]["problem"] == "too_short"
    assert "tiny-s3cret" not in str(info.value.problems)
    # Pydantic's own message would say "... not 11", leaking the secret's length.
    assert info.value.problems[0]["message"] == "Invalid secret value (details withheld)"


def test_non_secret_fields_keep_pydantic_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_DATABASE_URL", "postgresql://x@db/demo")
    monkeypatch.setenv("DEMO_SIGNING_SECRET", "0123456789abcdef-secret")
    monkeypatch.setenv("DEMO_TIMEOUT_SECONDS", "soon")
    with pytest.raises(ConfigError) as info:
        load_settings(DemoSettings, "demo")
    assert info.value.problems[0]["message"].startswith("Input should be a valid number")


def test_load_settings_or_exit_prints_structured_error_and_exits_78(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DEMO_DATABASE_URL", raising=False)
    monkeypatch.delenv("DEMO_SIGNING_SECRET", raising=False)
    with pytest.raises(SystemExit) as info:
        load_settings_or_exit(DemoSettings, "demo")
    assert info.value.code == EX_CONFIG
    line = json.loads(capsys.readouterr().err.strip())
    assert line["event"] == "config.invalid"
    assert {p["variable"] for p in line["problems"]} == {
        "DEMO_DATABASE_URL",
        "DEMO_SIGNING_SECRET",
    }


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("postgresql://svc:pa55@db:5432/app", "postgresql://svc:***@db:5432/app"),
        ("postgresql://svc@db/app", "postgresql://svc@db/app"),
        (
            "postgresql://db/app?user=a&password=pa55&sslmode=require",
            "postgresql://db/app?user=a&password=%2A%2A%2A&sslmode=require",
        ),
        ("postgresql://u:p@[::1]:5433/app", "postgresql://u:***@[::1]:5433/app"),
    ],
)
def test_redact_dsn(dsn: str, expected: str) -> None:
    assert redact_dsn(dsn) == expected
    assert "pa55" not in redact_dsn(dsn)


def test_redacted_config_hides_secrets_and_reports_source(demo_env: None) -> None:
    rows = {r["variable"]: r for r in redacted_config(load_settings(DemoSettings, "demo"))}
    assert rows["DEMO_DATABASE_URL"]["value"] == "postgresql://svc:***@db:5432/demo"
    assert rows["DEMO_SIGNING_SECRET"] == {
        "variable": "DEMO_SIGNING_SECRET",
        "value": "[set]",
        "secret": True,
        "source": "environment",
    }
    assert rows["DEMO_TIMEOUT_SECONDS"]["source"] == "default"
    assert rows["DEMO_TIMEOUT_SECONDS"]["value"] == 5.0
    assert "pa55word" not in json.dumps(rows)
    assert "0123456789abcdef" not in json.dumps(rows)


def _client(settings: BaseServiceSettings, ok: bool = True) -> TestClient:
    async def database() -> CheckResult:
        return CheckResult(ok, {} if ok else {"reason": "connection_refused"})

    async def crashes() -> CheckResult:
        raise RuntimeError("password=leaky")

    checks = {"database": database}
    if not ok:
        checks["other"] = crashes
    return TestClient(build_app("demo", settings, checks))


def test_live_and_ready(demo_env: None) -> None:
    client = _client(load_settings(DemoSettings, "demo"))
    assert client.get("/health/live").json()["status"] == "ok"
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"]["database"]["status"] == "ok"


def test_not_ready_reports_classified_reasons_only(demo_env: None) -> None:
    client = _client(load_settings(DemoSettings, "demo"), ok=False)
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["database"]["reason"] == "connection_refused"
    assert body["checks"]["other"] == {
        "status": "error",
        "reason": "check_crashed",
        "exc_type": "RuntimeError",
    }
    assert "leaky" not in resp.text
    # Liveness stays green: a broken dependency must not get the process restarted.
    assert client.get("/health/live").status_code == 200


def test_diagnostics_requires_token(demo_env: None) -> None:
    client = _client(load_settings(DemoSettings, "demo"))
    assert client.get("/diagnostics/config").status_code == 403
    assert (
        client.get("/diagnostics/config", headers={"X-Diagnostics-Token": "wrong"}).status_code
        == 403
    )
    resp = client.get("/diagnostics/config", headers={"X-Diagnostics-Token": "diag-token"})
    assert resp.status_code == 200
    assert "pa55word" not in resp.text
    assert "diag-token" not in resp.text


def test_diagnostics_disabled_without_token(
    demo_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DEMO_DIAGNOSTICS_TOKEN")
    client = _client(load_settings(DemoSettings, "demo"))
    assert client.get("/diagnostics/config").status_code == 404


def test_slow_check_is_cut_off_at_its_timeout() -> None:
    import asyncio
    import time

    from ifl.common.health import run_check

    async def hangs() -> CheckResult:
        await asyncio.sleep(10)
        return CheckResult(True)

    started = time.perf_counter()
    result = asyncio.run(run_check(hangs, 0.2))
    assert result == {"status": "error", "reason": "timeout", "timeout_s": 0.2}
    assert time.perf_counter() - started < 2
