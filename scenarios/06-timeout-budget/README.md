# Scenario 06: Timeout budget misconfiguration

**Category:** timeouts / service configuration · **Services:** gateway, users, auth ·
**Tests:** [`tests/scenarios/test_06_timeout_budget.py`](../../tests/scenarios/test_06_timeout_budget.py)

## Symptom

During a slowdown in the users service:

- Clients report **"request timed out"** with nothing else: no status code, no error body, no
  correlation ID to hand to support.
- Server dashboards show **those same requests succeeding** with `200`.
- Some users exist twice in the client's records, or clients see `409 email_taken` on a
  "first" attempt.

## Reproduce

```bash
pytest tests/scenarios/test_06_timeout_budget.py -k reproduce
```

| Setting | Value | Note |
|---------|-------|------|
| `USERS_FAULT_LATENCY_MS` | 3000 | **fault injection**: adds 3 s to every `/users` request; logged as `fault_injection.enabled` at startup |
| `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` | 10 | the misconfiguration |
| client timeout | 2 s | |

## Investigate

The client has no correlation ID, because no response ever arrived. If the client sends its
own `X-Correlation-ID` (the test does), the gateway logs can be searched by it. Real lines:

```json
{"service": "gateway", "event": "http.request", "correlation_id": "s06-read", "method": "GET", "path": "/api/users", "status": 200, "duration_ms": 3010.7}
```

The gateway recorded a 200 that took 3 s, a second **after** the client gave up at 2 s. The
gateway did the work, held a connection to users, and sent a response to a closed socket.

For writes it is worse: the client's `POST /api/users` timed out, but the user was created.
Its retry gets `409 email_taken`. The test reproduces exactly that sequence.

## Root cause

Timeouts along a call chain must **shrink** toward the backend:

```text
client deadline (2 s)  >  gateway → upstream timeout  >  upstream's own work
```

Here the gateway allowed 10 s for an upstream call inside a client budget of 2 s, so the
client always gave up first. Only the layer that gives up first gets to report what
happened, and the client can only report "timeout".

## Fix

Set `GATEWAY_UPSTREAM_TIMEOUT_SECONDS` below the shortest client deadline you support (here,
1 s). The gateway now gives up first and returns something actionable within the client's
budget:

```json
{"error": {"code": "upstream_timeout", "message": "users did not respond within 1.0s",
           "correlation_id": "s06-fixed", "details": [{"upstream": "users", "timeout_s": 1.0}]}}
```

with matching gateway log lines (real output):

```json
{"service": "gateway", "event": "gateway.upstream_timeout", "correlation_id": "s06-fixed", "upstream": "users", "path": "/users", "timeout_s": 1.0, "exc_type": "ReadTimeout"}
{"service": "gateway", "event": "http.request", "correlation_id": "s06-fixed", "path": "/api/users", "status": 504, "duration_ms": 1008.27}
```

The client now knows which upstream was slow and has an ID to report.

### What the fix does not do

A `504` on a write means **outcome unknown**, not "nothing happened". The gateway stops
waiting, but users still finishes the insert it already started.
`test_fix_504_on_a_write_means_outcome_unknown` asserts this: after the 504, the user
exists. Clients must reconcile (look the record up by email) before retrying. An
`Idempotency-Key` header stored by users would make retries safe; it is not implemented and
is listed as future work.

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_client_gives_up_first_and_sees_nothing_useful` | client `ReadTimeout` at 2 s; gateway logs 200 after 3 s or more; a timed-out POST actually created the user; the retry gets 409 |
| `test_fix_gateway_timeout_inside_client_budget_returns_actionable_504` | 504 `upstream_timeout` between 1 s and 2 s, naming the upstream, with the correlation ID in body and logs |
| `test_fix_504_on_a_write_means_outcome_unknown` | the documented limitation, asserted rather than hidden |

## Prevention

- Write the timeout budget down per hop and review changes to it like an API change.
- Prefer passing the remaining deadline downstream (for example a `Request-Timeout` header)
  over fixed per-hop values. Not implemented here; fixed values keep the lab simple.
