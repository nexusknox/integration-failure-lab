# Engineering log

Real defects found while building the lab, with root cause, fix and the test that guards
against regression. Scenario write-ups live under [`scenarios/`](../scenarios/); this file is
for problems in the lab's own code.

## 1. Database pool recovered slowly after long outages

- **Found by:** `tests/integration/test_db.py::test_database_starts_without_server_and_recovers_from_outage`
  and a measurement script during development.
- **Symptom:** after PostgreSQL came back, the service kept reporting `not_ready` for many
  seconds. With a 20 s outage, recovery took 13.0 s; the delay grows with outage length.
- **Root cause:** psycopg_pool retries a failed connection with a delay that doubles each time
  (1, 2, 4, 8 s, ...) and is capped only by `reconnect_timeout`. The first version set
  `reconnect_timeout` to 24 hours, so a long outage left the next retry far in the future.
- **Fix:** `reconnect_timeout_s=5.0`. The pool abandons a retry chain after 5 s; the next
  request waiting for a connection starts a new chain at a 1 s delay. Measured recovery after
  the same 20 s outage: under one 0.5 s poll interval.
- **Guard:** the outage test asserts recovery within its wait window; the reasoning is in a
  comment next to the setting in `src/ifl/common/db.py`.

## 2. Readiness reported `pool_timeout` when the database was down

- **Found by:** the same test, which expected `connection_refused` while PostgreSQL was stopped.
- **Symptom:** every database failure surfaced as `pool_timeout`, which cannot distinguish
  "database down", "wrong password" and "pool saturated by slow queries". Those need
  different responses from an operator.
- **Root cause:** a pool checkout that times out raises `PoolTimeout`; the underlying
  connection error stays inside the pool's background worker.
- **Fix:** `Database.diagnose()` makes one direct connection attempt when it sees a
  `PoolTimeout`, then reports the real reason (`connection_refused`,
  `authentication_failed`, ...) or `pool_exhausted` if the database is reachable. Used only by
  readiness and the migration loop, never per request.
- **Guards:** `test_classify_real_connection_failures`,
  `test_saturated_pool_is_reported_as_exhausted_not_as_database_down`.

## 3. Startup errors disclosed the length of a rejected secret

- **Found by:** reading the real output captured for scenario 05.
- **Symptom:** a too-short `AUTH_TOKEN_PEPPER` produced
  `"Value should have at least 16 items after validation, not 8"` in the startup log.
- **Root cause:** `load_settings` already dropped the submitted value, but passed Pydantic's
  message through unchanged, and that message describes the value.
- **Fix:** for `SecretStr` fields, keep the error type (`too_short`) and replace the message
  with `"Invalid secret value (details withheld)"`. Non-secret fields keep Pydantic's message,
  which is useful there.
- **Guards:** `tests/unit/test_settings_and_health.py::test_too_short_secret_reported_without_echoing_it`
  and `test_non_secret_fields_keep_pydantic_messages`.
