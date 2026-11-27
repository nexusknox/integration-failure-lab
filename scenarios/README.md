# Scenarios

Each scenario reproduces a real class of integration failure on the running services, shows
how to diagnose it with the lab's logs, health endpoints and diagnostics, and verifies a
reference fix. Every claim in a write-up is backed by an assertion in its test file, and
every log line quoted in a write-up was captured from a test run.

| # | Scenario | Failure | Reference fix | Tests |
|---|----------|---------|---------------|-------|
| 01 | [Expired credentials](01-expired-credentials/README.md) | client caches a bearer token past its TTL | refresh proactively; retry once on `token_expired` | 4 |
| 02 | [Incorrect API payloads](02-invalid-payload/README.md) | v1 payload, form encoding, truncated JSON against the v2 contract | send the v2 payload; read `details[].type` | 7 |
| 03 | [Database connection failures](03-database-unavailable/README.md) | outage at runtime; wrong password, database or port | restore the database (no restart needed); correct the URL | 4 |
| 04 | [Webhook retries](04-webhook-retries/README.md) | slow acknowledgement + timeout makes a naive consumer process one event 3 times | consumer de-duplicates on `Webhook-Id` | 4 |
| 05 | [Missing environment variables](05-missing-env/README.md) | missing, empty, malformed or inconsistent settings; an optional feature silently off | supply the variables; exit code 78 names them | 6 |
| 06 | [Timeout budget](06-timeout-budget/README.md) | gateway waits longer than the client, so the client gets a bare timeout | gateway timeout below the client deadline gives an actionable 504 | 3 |

## Running them

With the test harness (real processes, throwaway PostgreSQL; needs PostgreSQL server binaries
and a non-root user):

```bash
pytest -m scenario                                         # all scenarios
pytest tests/scenarios/test_04_webhook_retries.py -v       # one scenario
```

On the Docker Compose stack, combine the base file with a scenario override:

```bash
docker compose -f docker-compose.yml -f compose/scenarios/04-webhook-retries.yml up --build --wait
RECEIVER_IDEMPOTENT=true docker compose -f docker-compose.yml -f compose/scenarios/04-webhook-retries.yml up --wait
```

Scenario 02 needs no override (send the bad payloads to the gateway). Scenario 03's outage
variant is `docker compose stop postgres` / `docker compose start postgres`.

## Reading a scenario

Each write-up has the same sections: **Symptom** (what a user or on-call engineer sees),
**Reproduce**, **Investigate** (which endpoint or log line answers which question),
**Root cause**, **Fix**, and **Verification** (which test proves which claim).
