"""Run one service: ``python -m ifl.serve <service> [--host H] [--port P]``.

Configuration is validated before anything else happens; an invalid environment exits with
code 78 and a structured error on stderr (see ``ifl.common.app.load_settings_or_exit``).
"""

from __future__ import annotations

import argparse
import importlib
import logging
from typing import Any

import uvicorn

from ifl.common.app import load_settings_or_exit
from ifl.common.logs import configure_logging, log_event

SERVICES = {
    "auth": "ifl.auth.app",
    "gateway": "ifl.gateway.app",
    "receiver": "ifl.receiver.app",
    "users": "ifl.users.app",
    "webhooks": "ifl.webhooks.app",
}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m ifl.serve")
    parser.add_argument("service", choices=sorted(SERVICES))
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104 - containers bind all interfaces
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    module: Any = importlib.import_module(SERVICES[args.service])
    settings = load_settings_or_exit(module.Settings, args.service)
    configure_logging(args.service, settings.log_level)
    log_event(
        logging.getLogger("ifl.startup"),
        "service.starting",
        host=args.host,
        port=args.port,
    )
    app = module.create_app(settings)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
