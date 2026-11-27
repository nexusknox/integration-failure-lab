# Integration Failure Lab

[![CI](https://github.com/nexusknox/integration-failure-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/nexusknox/integration-failure-lab/actions/workflows/ci.yml)

A small multi-service system built to **reproduce, investigate and fix** realistic integration
failures: expired credentials, bad payloads, database outages, webhook retries, missing
configuration and timeout misconfiguration.

Every failure is produced by real processes talking over real HTTP to a real PostgreSQL server.
Nothing between services is mocked, and every scenario has a reproduction test, a root-cause
write-up and a verified fix.

```text
                 ┌──────────────────────── internal network ────────────────────────┐
  client ──HTTP──▶ gateway :8000 ──introspect──▶ auth :8001 ──────────┐              │
                 │     │                                               ▼              │
                 │     └──X-Authenticated-Subject──▶ users :8002 ──▶ PostgreSQL       │
                 │                                     │  user.created   ▲  (db per   │
                 │                                     ▼                 │  service)  │
                 │                               webhooks :8003 ─────────┘            │
                 │                                     │ signed POST, retries         │
                 │                                     ▼                              │
                 │                               receiver :8004  (configurable        │
                 │                                                downstream)         │
                 └───────────────────────────────────────────────────────────────────┘
```

| Service | Role |
|---------|------|
| **gateway** | only client-facing service; checks tokens with auth, forwards to users, maps upstream failures to 502/503/504 without hiding upstream 4xx |
| **auth** | scrypt-hashed credentials; opaque tokens stored as HMAC-SHA256; introspection says `token_expired` or `token_unknown` |
| **users** | user records with strict v2 validation; publishes `user.created` |
| **webhooks** | subscriptions; at-least-once delivery with leases, capped exponential backoff with jitter, `Retry-After`, dead letters, redrive |
| **receiver** | a real webhook consumer whose failure behaviour is set by configuration, to reproduce downstream conditions |

Design decisions and trade-offs: [ADR-0001](docs/adr/0001-architecture.md). Defects found while
building the lab, with root causes and regression tests: [engineering log](docs/engineering-log.md).

## Scenarios

| # | Scenario | What goes wrong |
|---|----------|-----------------|
| 01 | [Expired credentials](scenarios/01-expired-credentials/README.md) | client caches a token past its TTL |
| 02 | [Incorrect API payloads](scenarios/02-invalid-payload/README.md) | old contract, wrong encoding, truncated JSON |
| 03 | [Database connection failures](scenarios/03-database-unavailable/README.md) | outage; wrong password, database or port |
| 04 | [Webhook retries](scenarios/04-webhook-retries/README.md) | timeouts plus a non-idempotent consumer cause duplicate processing |
| 05 | [Missing environment variables](scenarios/05-missing-env/README.md) | missing, empty or inconsistent settings |
| 06 | [Timeout budget](scenarios/06-timeout-budget/README.md) | gateway outwaits its clients |

See [scenarios/README.md](scenarios/README.md) for how to run them.

## Diagnostic tooling

| Tool | Where | Answers |
|------|-------|---------|
| Correlation IDs | `X-Correlation-ID` on every response, in every log line and error body, forwarded to upstreams, stored with webhook deliveries | "what happened to *this* request, across every service, including its background webhook?" |
| Structured logs | one JSON object per line on stdout; secrets redacted by key name as a last line of defence | grep- and `jq`-able evidence |
| `GET /health/live` | every service | is the process serving? (never checks dependencies, so an outage does not trigger restart loops) |
| `GET /health/ready` | every service | are dependencies OK? Classified reasons such as `connection_refused`, `authentication_failed`, `pool_exhausted`, `wrong_service` |
| `GET /diagnostics/config` | every service, with `X-Diagnostics-Token` | effective configuration, the source of each value (environment or default), secrets shown as `[set]`, DSN passwords masked |
| `GET /deliveries/{id}` | webhooks | per-attempt history: status code, error, duration, outcome |
| Startup validation | every service | bad configuration exits with code 78 and one JSON line naming every offending variable |

Example: following one request across services with `jq`:

```bash
docker compose logs --no-log-prefix | grep '^{' | jq -c 'select(.correlation_id == "my-trace-1")'
```

## Quick start (Docker Compose)

```bash
docker compose up --build --wait
python scripts/smoke.py          # user -> webhook round trip, checks correlation ID propagation
```

The gateway is on `http://127.0.0.1:8000`; the other services are on 8001–8004, bound to
loopback for investigation. All credentials in `docker-compose.yml` are lab defaults
(override with `.env`, see `.env.example`).

## Development and tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy
pytest                  # everything
pytest -m scenario      # scenarios only
pytest tests/unit       # no PostgreSQL needed
```

Integration and scenario tests start a throwaway PostgreSQL cluster (`initdb` with a random
port and password auth over TCP) and run each service as a real `python -m ifl.serve`
process. They need the PostgreSQL server binaries (found under `/usr/lib/postgresql/*/bin`,
or set `IFL_PG_BIN`) and a **non-root** user, because PostgreSQL refuses to run as root.
Without them the tests skip, unless `IFL_REQUIRE_POSTGRES=1` (set in CI) makes that a
failure.

## Verification status

What has actually been run, and where:

| Check | Result | Environment |
|-------|--------|-------------|
| ruff, ruff format, mypy --strict | pass | local, Python 3.13 |
| Full test suite (unit, integration, scenarios) | **148 passed** | local Linux, Python 3.13.18, PostgreSQL 16.15 |
| Full test suite on the minimum Python | **148 passed** | local Linux, Python 3.11.18, PostgreSQL 16.15 |
| Compose PostgreSQL init script (roles, isolation) | verified | local PostgreSQL 16, same `psql` invocation |
| Smoke script | pass | against locally started service processes |
| GitHub Actions, all five jobs (`static`, `tests` on 3.11 / 3.12 / 3.13, `compose`) | **pass** | [run 45972947522](https://github.com/nexusknox/integration-failure-lab/actions/runs/45972947522) on commit `ab82c8d`, ubuntu-24.04 |
| Docker image build, Compose stack healthy (`up --wait`), Compose smoke test, scenario 05 exit code 78 on Compose | **pass** | `compose` job of the same run; the first time Docker was exercised, since container registries were unreachable from the development environment |

## Known limitations

These are deliberate scope limits, documented rather than hidden:

- **No service-to-service authentication.** Internal endpoints (`/auth/introspect`,
  `/events`, `/subscriptions`, the receiver) trust the network. Compose binds ports to
  loopback only.
- **Dual write in users.** `user.created` is posted after the database commit; if webhooks is
  down the event is lost (logged as `event.publish_failed`, covered by a test). Fix: a
  transactional outbox.
- **No idempotency keys for writes.** A `504` on `POST /api/users` means "outcome unknown"
  (asserted in scenario 06). Fix: store an `Idempotency-Key` per request.
- **Webhook subscription URLs are not SSRF-filtered.** Acceptable only because subscriptions
  are an internal admin action here.
- **The receiver keeps state in memory.** One process models one consumer for one test.
- **Fixed per-hop timeouts** rather than deadline propagation.
- **Expired tokens are never purged** from the `tokens` table.

## Project layout

```text
src/ifl/common/      shared: logging, correlation IDs, errors, settings, health, database
src/ifl/<service>/   auth, users, gateway, webhooks, receiver (app.py + SQL migrations)
src/ifl/client.py    reference client (scenario 01 fix)
src/ifl/serve.py     python -m ifl.serve <service>
tests/unit/          pure logic, no I/O
tests/integration/   each service as a real process against real PostgreSQL
tests/scenarios/     one file per scenario: reproduce, fix, regression
tests/support/       throwaway PostgreSQL cluster, process launcher, stack builder
scenarios/           one write-up per scenario
compose/             PostgreSQL init script and per-scenario Compose overrides
docs/                ADR and engineering log
```
