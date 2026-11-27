# Scenario 02: Incorrect API payloads

**Category:** API contract · **Services:** gateway, users · **Tests:**
[`tests/scenarios/test_02_invalid_payload.py`](../../tests/scenarios/test_02_invalid_payload.py)

## Symptom

After the users API moved to its v2 contract (`full_name` instead of `name`), an older client
starts failing on every create:

```http
POST /api/users
{"email": "not-an-email", "name": "Old Client"}

HTTP/1.1 422 Unprocessable Entity
{"error": {"code": "validation_error", "message": "Request payload failed validation", "correlation_id": "s02-v1",
  "details": [
    {"loc": ["body", "email"], "msg": "value is not a valid email address: An email address must have an @-sign.", "type": "value_error"},
    {"loc": ["body", "full_name"], "msg": "Field required", "type": "missing"},
    {"loc": ["body", "name"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}]}}
```

That body is from a real test run.

## Reproduce

```bash
pytest tests/scenarios/test_02_invalid_payload.py -k reproduce
```

## Investigate

The response already contains the diagnosis. Each `details` entry names a location and a
stable error `type`:

| `type` | Meaning | Typical client bug |
|--------|---------|--------------------|
| `missing` | required field absent | old field name (`name` instead of `full_name`) |
| `extra_forbidden` | field the API does not know | old or misspelled field |
| `value_error` / `string_type` | value present but invalid | bad email, number sent as a string field |
| `model_attributes_type` at `["body"]` | body is not a JSON object | form-encoded body, or a JSON array |
| `json_invalid` at `["body", N]` | body is not valid JSON; `N` is the byte offset where parsing failed | truncated or hand-built JSON |

Every `type` above comes from a test case. To confirm where the 422 came from, follow the
correlation ID: the users access log records `status: 422`, and the gateway has **no**
`gateway.upstream_error` line, so the gateway relayed the answer rather than failing.

## Root cause

The client sends the v1 shape. The v2 model sets `extra="forbid"`, so unknown fields are
rejected instead of silently dropped. Without that setting, `name` would be ignored and the
client would only see "full_name: Field required", which hides the real cause: a field was
*renamed*.

Two server-side decisions make this diagnosable rather than mysterious:

1. **The gateway passes upstream 4xx through unchanged.** A gateway that maps every non-2xx to
   `502` would turn a client bug into what looks like a server outage.
2. **Validation details never echo submitted values.** Only `loc`, `msg` and `type` are
   returned; Pydantic's `input` and `ctx` are dropped. A payload containing a token or
   password in the wrong field must not be reflected in responses or logs.

## Fix

Send the v2 payload:

```json
{"email": "new.client@example.com", "full_name": "New Client"}
```

with `Content-Type: application/json`.

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_v1_payload_is_rejected_with_field_level_errors` | exact field errors; the gateway relayed the 422 (users logged 422, gateway logged no upstream error) |
| `test_reproduce_other_malformed_requests[*]` | form-encoded, truncated JSON, wrong type, array body: each with its distinct error type |
| `test_fix_v2_payload_is_accepted` | 201 with the corrected payload |
| `test_regression_error_details_never_echo_submitted_values` | a secret-looking value is absent from the response and from gateway and users logs |

## Prevention

- Version payloads explicitly, and keep `extra="forbid"` on write models so renames fail loudly.
- Clients should branch on `error.code` and `details[].type`, never on `message` text.
