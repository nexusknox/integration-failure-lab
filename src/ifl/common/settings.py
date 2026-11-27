"""Service configuration: validated once, before the server starts.

Each service subclasses :class:`BaseServiceSettings` with its own ``env_prefix`` (``AUTH_``,
``USERS_`` ...), so every variable a service reads is namespaced and greppable. Secrets are
``SecretStr`` so they never appear in ``repr`` output, logs or the diagnostics endpoint.
"""

from __future__ import annotations

from typing import Any, Literal, TypeVar, get_args
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

EX_CONFIG = 78  # sysexits.h: configuration error

S = TypeVar("S", bound="BaseServiceSettings")


class BaseServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Enables GET /diagnostics/config when set. Unset means the endpoint returns 404.
    diagnostics_token: SecretStr | None = None

    @classmethod
    def env_name(cls, field: str) -> str:
        prefix = cls.model_config.get("env_prefix", "") or ""
        return f"{prefix}{field}".upper()


class ConfigError(Exception):
    """Raised when the environment does not describe a runnable service."""

    def __init__(self, service: str, problems: list[dict[str, str]]) -> None:
        self.service = service
        self.problems = problems
        names = ", ".join(p["variable"] for p in problems)
        super().__init__(f"{service}: invalid configuration ({names})")


def _is_secret_field(settings_cls: type[BaseServiceSettings], field: str) -> bool:
    info = settings_cls.model_fields.get(field)
    if info is None:
        return False
    annotation = info.annotation
    return annotation is SecretStr or SecretStr in get_args(annotation)


def load_settings(settings_cls: type[S], service: str) -> S:
    """Instantiate settings from the environment or raise :class:`ConfigError`.

    The error lists each offending variable with Pydantic's error type and message. The
    submitted value is deliberately left out: it may be a secret. For secret fields the
    message is replaced too, because Pydantic's messages can describe the value (for example
    "at least 16 items ..., not 8" reveals a rejected secret's length).
    """
    try:
        return settings_cls()
    except ValidationError as exc:
        problems = []
        for err in exc.errors(include_input=False, include_url=False):
            field = str(err["loc"][0]) if err["loc"] else "?"
            message = err["msg"]
            if _is_secret_field(settings_cls, field) and err["type"] != "missing":
                message = "Invalid secret value (details withheld)"
            problems.append(
                {
                    "variable": settings_cls.env_name(field),
                    "problem": err["type"],
                    "message": message,
                }
            )
        raise ConfigError(service, problems) from None


def redact_dsn(dsn: str) -> str:
    """Show a connection URL's scheme, user, host, port and database, but never its password."""
    try:
        parts = urlsplit(dsn)
        host = parts.hostname or ""
        if ":" in host:  # IPv6 literal
            host = f"[{host}]"
        netloc = host
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        if parts.username:
            secret = ":***" if parts.password is not None else ""
            netloc = f"{parts.username}{secret}@{netloc}"
        query = urlencode(
            [
                (k, "***" if "pass" in k.lower() else v)
                for k, v in parse_qsl(parts.query, keep_blank_values=True)
            ]
        )
        return urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    except ValueError:
        return "[unparseable, redacted]"


def redacted_config(settings: BaseServiceSettings) -> list[dict[str, Any]]:
    """Describe every setting: its variable name, a safe value, and where it came from."""
    rows: list[dict[str, Any]] = []
    explicitly_set = settings.model_fields_set
    for name in type(settings).model_fields:
        value = getattr(settings, name)
        secret = isinstance(value, SecretStr)
        shown: Any
        if secret:
            raw = value.get_secret_value()
            shown = redact_dsn(raw) if name.endswith("_url") else "[set]"
        elif value is None:
            shown = None
        elif isinstance(value, str | int | float | bool):
            shown = value
        else:
            shown = str(value)
        rows.append(
            {
                "variable": type(settings).env_name(name),
                "value": shown,
                "secret": secret,
                "source": "environment" if name in explicitly_set else "default",
            }
        )
    return rows
