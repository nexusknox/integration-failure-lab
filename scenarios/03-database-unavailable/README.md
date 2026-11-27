# Scenario 03: Database connection failures

**Category:** infrastructure dependency · **Services:** auth, users, gateway, PostgreSQL ·
**Tests:** [`tests/scenarios/test_03_database_unavailable.py`](../../tests/scenarios/test_03_database_unavailable.py)

Two variants that look alike to a client but need different responses:

- **A. Outage:** the database was working and stops (restart, failover, network partition).
- **B. Misconfiguration:** the service was deployed with a wrong `*_DATABASE_URL`: an old
  password, a typo in the database name, the wrong port.

## Symptom

Clients get fast `503`s:

```json
{"error": {"code": "dependency_unavailable", "message": "Authentication is temporarily unavailable",
           "correlation_id": "s03-outage", "details": [{"upstream": "auth", "upstream_code": "dependency_unavailable"}]}}
```

The process stays up, and `GET /health/live` returns `200`, so an orchestrator does not
restart it. `GET /health/ready` returns `503` with the reason.

## Reproduce

```bash
pytest tests/scenarios/test_03_database_unavailable.py
```

Variant A stops a test-owned PostgreSQL cluster under a running stack, then starts it again.
Variant B starts `users` with each of three wrong URLs.

## Investigate

1. **Which dependency?** `details[0].upstream` names the service whose dependency failed.
   Here it is `auth`, not `users`: the gateway introspects the token before calling users, and
   both share the database server. The first service to touch the dead dependency reports it.
2. **Why?** Ask the service's readiness endpoint. It gives a classified reason, never raw
   exception text (which can contain hostnames and usernames). Real output with the database
   stopped:

   ```json
   {"status": "not_ready", "service": "users",
    "checks": {"database": {"status": "error", "latency_ms": 1501.11, "reason": "connection_refused"}}}
   ```

   The 1.5 s latency is the readiness check's own pool timeout; the direct probe that follows
   it is what yields `connection_refused`.

   | `reason` | Meaning | Likely cause |
   |----------|---------|--------------|
   | `connection_refused` | nothing listening at host:port | database down, wrong port |
   | `authentication_failed` | server reached, credentials rejected | rotated password, wrong user |
   | `database_missing` | server reached, database name unknown | typo, wrong environment |
   | `dns_failure` | hostname does not resolve | wrong host, missing DNS entry |
   | `pool_exhausted` | database reachable, pool saturated | slow queries or a connection leak, not an outage |

3. **Is the configuration right?** `/diagnostics/config` shows the URL with the password
   masked (real output; the port and database name are per test run):

   ```json
   {"variable": "USERS_DATABASE_URL", "value": "postgresql://postgres:***@127.0.0.1:59279/users_296d8f2e69",
    "secret": true, "source": "environment"}
   ```

   Host, port, user and database are visible; the password never is.
4. **Logs.** These lines are from real test runs:

   ```json
   {"service": "auth", "event": "db.unavailable", "correlation_id": "s03-outage", "reason": "pool_timeout", "exc_type": "PoolTimeout"}
   {"service": "gateway", "event": "http.request", "correlation_id": "s03-outage", "path": "/api/users", "status": 503, "duration_ms": 2004.36}
   {"service": "users", "event": "db.migrations_failed", "reason": "authentication_failed", "exc_type": "PoolTimeout", "retry_in_s": 0.5}
   ```

   The per-request log says `pool_timeout` because request handling does not probe further, to
   stay cheap. Readiness and the migration loop do probe, which is why they report the
   specific cause (`authentication_failed`) even though the exception was a `PoolTimeout`.
   See engineering-log entry 2.

## Root cause

- **A:** PostgreSQL stopped. Pooled connections die and new ones are refused.
- **B:** the URL points at the wrong credentials, database or port.

## Fix

- **A:** restore the database. **No service restart is needed.** Each checkout validates its
  connection, so dead connections are discarded, and `reconnect_timeout_s=5` keeps the retry
  delay short after a long outage (engineering-log entry 1). The test asserts the `users` PID
  is unchanged after recovery.
- **B:** correct the variable and redeploy. The test starts a corrected process and asserts it
  becomes ready.

## Design decisions this scenario exercises

- **Fail fast:** a request waits at most the pool acquire timeout (2 s; measured 2004 ms in
  the run above) rather than hanging until the client gives up.
- **Liveness does not touch dependencies:** a database outage must not trigger restart loops
  across every service that uses it.
- **Start without the database:** migrations retry in the background. A service that
  crash-loops at startup hides the reason behind restart noise. This one stays up and says
  `authentication_failed`.

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_outage_and_verify_recovery_without_restart` | 503 within 6 s, the upstream named, live 200 / ready 503 `connection_refused`, recovery with the same PID |
| `test_reproduce_misconfigured_url_and_verify_fix[wrong-password]` | `authentication_failed`; password masked in diagnostics and absent from logs |
| `test_reproduce_misconfigured_url_and_verify_fix[wrong-database]` | `database_missing` |
| `test_reproduce_misconfigured_url_and_verify_fix[wrong-port]` | `connection_refused` |
| `tests/integration/test_db.py` | pool-level regression tests, including `pool_exhausted` |
