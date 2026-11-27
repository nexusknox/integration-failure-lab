# Scenario 01: Expired credentials

**Category:** authentication · **Services:** gateway, auth · **Tests:**
[`tests/scenarios/test_01_expired_credentials.py`](../../tests/scenarios/test_01_expired_credentials.py)

## Symptom

A long-running client (a batch job, a worker) works for a while, then every request fails:

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer realm="ifl", error="invalid_token", error_description="The access token expired"
X-Correlation-ID: s01-expired

{"error": {"code": "token_expired", "message": "The access token expired", "correlation_id": "s01-expired"}}
```

Restarting the client "fixes" it, which is why this failure often goes unexplained.

## Reproduce

```bash
pytest tests/scenarios/test_01_expired_credentials.py -k reproduce
```

The test sets `AUTH_TOKEN_TTL_SECONDS=2`, logs in once, waits 2.5 s and calls
`GET /api/users` again with the original token.

## Investigate

1. **Read the error code, not just the status.** `token_expired` and `invalid_token` are both
   401, but they mean different things: the first is a normal lifecycle event, the second is a
   bad or forged credential.
2. **Follow the correlation ID** from the response into the logs. These lines come from a real
   test run (trimmed):

   ```json
   {"service": "gateway", "event": "gateway.auth_rejected", "correlation_id": "s01-expired", "reason": "token_expired"}
   {"service": "auth", "event": "auth.token_rejected", "correlation_id": "s01-expired", "reason": "token_expired", "username": "batch_job", "expired_at": "2026-11-27T08:38:50.856573+00:00"}
   ```

   Auth names the account and the exact expiry time. Comparing `expired_at` with the time the
   token was issued (`auth.token_issued`) shows the TTL in effect.
3. **Check the configured TTL** without exposing secrets:

   ```bash
   curl -s -H "X-Diagnostics-Token: $AUTH_DIAGNOSTICS_TOKEN" http://auth:8001/diagnostics/config
   ```

   The `AUTH_TOKEN_TTL_SECONDS` row shows its value and whether it came from the environment
   or the default (900 s).

## Root cause

The client fetched a token once and cached it for the life of the process. Tokens are valid
for `AUTH_TOKEN_TTL_SECONDS`; after that, introspection returns `active: false` with
`reason: token_expired`, and the gateway rejects every request. Nothing in the client reads
`expires_in` from the token response or reacts to `token_expired`.

Expiry is evaluated with the database clock (`expires_at > now()`), so this is not clock skew
between services. A client clock that runs slow would make it worse, which is why the fix
measures lifetime on the client's own monotonic clock rather than comparing timestamps.

## Fix

The reference client, [`ifl.client.GatewayClient`](../../src/ifl/client.py):

- refreshes **proactively** when the token is within `refresh_margin_s` of `expires_in`,
  measured from when the login request was sent;
- on `401 token_expired`, logs in again and **retries once**;
- never retries `invalid_token` or `missing_credentials`, because re-sending a bad credential
  cannot succeed and would hide a revoked or wrong secret.

```python
with GatewayClient("http://localhost:8000", "batch_job", password) as client:
    client.request("GET", "/api/users")   # logs in, refreshes and retries as needed
```

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_naive_client_fails_with_token_expired` | the symptom, the challenge header and the log evidence in both services |
| `test_fix_reference_client_refreshes_and_succeeds` | proactive refresh: a request after expiry succeeds, with 2 logins |
| `test_fix_reactive_retry_when_proactive_refresh_is_defeated` | the 401-retry path alone recovers (refresh margin disabled) |
| `test_regression_invalid_token_is_not_reported_as_expired` | a forged token is still `invalid_token`, not `token_expired` |
| `tests/unit/test_client.py` | the retry rules, including no retry on `invalid_token` |

## Prevention

- Treat `expires_in` as part of the token contract; never cache tokens without it.
- Alert on a rising rate of `auth.token_rejected` with `reason=token_expired` for one
  username: it usually means one client is not refreshing.
