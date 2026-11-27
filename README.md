# Integration Failure Lab

A small multi-service system built to reproduce, investigate and fix realistic integration
failures: expired credentials, bad payloads, database outages, webhook retries, missing
configuration and timeout misconfiguration.

> Status: under active development. This README describes only what is implemented and tested.

## Architecture

See [ADR-0001](docs/adr/0001-architecture.md) for the service topology and the reasons behind it.

## Development

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
ruff check . && mypy && pytest
```
