# Scenario 05: Missing or invalid environment variables

**Category:** configuration · **Services:** all · **Tests:**
[`tests/scenarios/test_05_missing_env.py`](../../tests/scenarios/test_05_missing_env.py)

## Symptom

After a deployment, a container exits immediately and the orchestrator reports a restart loop.
Or, more quietly, everything looks healthy but a feature has stopped working.

## Reproduce

```bash
pytest tests/scenarios/test_05_missing_env.py -k reproduce
```

## Investigate

Every service validates its whole configuration before it opens a port. On failure it writes
**one** JSON line to stderr and exits with code **78** (`EX_CONFIG` from `sysexits.h`), so
"bad configuration" is distinguishable from a crash (exit 1) by exit code alone. These lines
are from real test runs:

```json
{"level": "critical", "service": "auth", "event": "config.invalid",
 "problems": [{"variable": "AUTH_TOKEN_PEPPER", "problem": "missing", "message": "Field required"}],
 "exit_code": 78}
```

```json
{"level": "critical", "service": "gateway", "event": "config.invalid",
 "problems": [
   {"variable": "GATEWAY_AUTH_URL", "problem": "url_scheme", "message": "URL scheme should be 'http' or 'https'"},
   {"variable": "GATEWAY_USERS_URL", "problem": "missing", "message": "Field required"},
   {"variable": "GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "problem": "float_parsing", "message": "Input should be a valid number, unable to parse string as a number"}],
 "exit_code": 78}
```

Things to notice:

- **All problems at once.** Three mistakes produce one report, not three deploy-and-fail cycles.
- **Variable names, not field names.** `GATEWAY_USERS_URL` is exactly what to grep for in the
  deployment manifest.
- **No values.** The auth process had a database URL containing a password in its
  environment; it does not appear in the output. For secret settings the message is withheld
  too: a too-short `AUTH_TOKEN_PEPPER` reports `too_short` with
  `"Invalid secret value (details withheld)"`, because Pydantic's own message gives away the
  rejected value's length (engineering-log entry 3).
- `GATEWAY_AUTH_URL=auth:8001` fails as `url_scheme`: the parser reads `auth` as the scheme.
  The fix is `http://auth:8001`.

### The quiet variant

`USERS_WEBHOOKS_URL` is optional: without it, users runs but publishes no events. Nothing
fails, so nothing alerts. Two places show it:

```json
{"level": "warning", "service": "users", "event": "events.disabled", "reason": "USERS_WEBHOOKS_URL unset"}
```

and `/diagnostics/config`:

```json
{"variable": "USERS_WEBHOOKS_URL", "value": null, "secret": false, "source": "default"}
```

`source: default` answers "is this coming from my deployment at all?", a question that
otherwise needs shell access to the container.

## Root cause

The deployment omitted, misspelled or mistyped variables. The interesting part is the design
that makes it cheap to diagnose:

1. **Validate everything before serving.** A missing secret discovered at the first request
   becomes a 500 for a user, possibly long after the deploy.
2. **Relationships are validated too.** `WEBHOOKS_LEASE_SECONDS` must exceed
   `WEBHOOKS_DELIVERY_TIMEOUT_SECONDS`, otherwise a lease could expire mid-request and two
   workers would send the same delivery at once. Each value is valid alone; the combination is
   rejected at startup.
3. **Secrets have minimum strength.** `AUTH_TOKEN_PEPPER=changeme` is rejected (`too_short`).

## Fix

Provide the missing variables (see each service's `Settings` class, or the Compose file for
a complete working set) and redeploy. `test_fix_complete_configuration_starts_and_becomes_ready`
starts auth with a complete environment and asserts it becomes ready.

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_missing_secret_stops_auth_at_startup` | exit 78 within 10 s, one structured line, no secret in output, server never started |
| `test_reproduce_all_problems_reported_at_once` | three problems (`url_scheme`, `missing`, `float_parsing`) in one report |
| `test_reproduce_weak_secret_and_inconsistent_settings` | `too_short` for a weak secret; cross-field rule for lease versus timeout |
| `test_reproduce_optional_variable_silently_disables_a_feature` | startup warning plus `source: default` in diagnostics |
| `test_fix_complete_configuration_starts_and_becomes_ready` | the corrected environment works |
| `test_regression_error_line_is_machine_readable` | the exact JSON contract of the error line |
