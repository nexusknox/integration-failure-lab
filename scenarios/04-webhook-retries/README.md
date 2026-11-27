# Scenario 04: Webhook retries cause duplicate processing

**Category:** asynchronous delivery · **Services:** webhooks, receiver (and users/gateway for
the end-to-end path) · **Tests:**
[`tests/scenarios/test_04_webhook_retries.py`](../../tests/scenarios/test_04_webhook_retries.py)

## Symptom

Two teams report contradictory problems about the same event:

- **Our side:** the delivery is `dead`. Every attempt timed out, so we think the subscriber
  never got it.
- **The subscriber:** the customer received the same welcome email **three times**.

## Reproduce

```bash
pytest tests/scenarios/test_04_webhook_retries.py -k reproduce
```

Configuration under test:

| Setting | Value | Meaning |
|---------|-------|---------|
| `RECEIVER_PROCESS_DELAY_MS` | 1500 | the consumer does its work, then needs 1.5 s to respond |
| `WEBHOOKS_DELIVERY_TIMEOUT_SECONDS` | 1.0 | the sender waits 1 s per attempt |
| `WEBHOOKS_MAX_ATTEMPTS` | 3 | |
| `RECEIVER_IDEMPOTENT` | false | a naive consumer: every request is processed |

## Investigate

1. **The sender's attempt history** (`GET /deliveries/{id}`) shows three timeouts:

   ```text
   attempt  status_code  error    outcome
   1        null         timeout  retry
   2        null         timeout  retry
   3        null         timeout  dead
   ```

2. **Correlate both sides.** The delivery stores the correlation ID of the request that
   published the event, and the worker sends it with every attempt. These lines are from a
   real run, trimmed to the relevant fields:

   ```json
   {"service": "webhooks", "event": "webhook.retry_scheduled", "correlation_id": "s04-dup", "attempt": 1, "error": "timeout", "delay_s": 0.137, "delivery_id": "36796da6-..."}
   {"service": "webhooks", "event": "webhook.retry_scheduled", "correlation_id": "s04-dup", "attempt": 2, "error": "timeout", "delay_s": 0.393, "delivery_id": "36796da6-..."}
   {"service": "webhooks", "event": "webhook.dead_lettered",   "correlation_id": "s04-dup", "attempt": 3, "reason": "max_attempts_exhausted:timeout", "delivery_id": "36796da6-..."}
   {"service": "receiver", "event": "webhook.processed",       "correlation_id": "s04-dup", "webhook_id": "36796da6-..."}   (x3)
   ```

   The receiver's `webhook_id` equals the sender's `delivery_id`: one delivery, three
   processings. The growing `delay_s` is the capped exponential backoff with jitter.

## Root cause

Two things combine:

1. **A timeout does not mean "not delivered".** It means "outcome unknown". The consumer
   finished its work and was slow to acknowledge; the sender gave up and, correctly for an
   at-least-once system, sent it again.
2. **The consumer is not idempotent.** It ignores `Webhook-Id`, which is the same on every
   retry of a delivery, so each redelivery becomes a new side effect.

At-least-once delivery is the only guarantee a webhook sender can make over an unreliable
network. Exactly-once *processing* has to be built by the consumer.

## Fix

**Reference fix, consumer side:** de-duplicate on `Webhook-Id` before doing work
(`RECEIVER_IDEMPOTENT=true` switches the receiver to this code path). The first attempt is
processed; the retry is recognised and acknowledged immediately with
`{"status": "duplicate"}`, so the delivery succeeds on attempt 2:

```text
attempt  status_code  error    outcome
1        null         timeout  retry
2        200          null     success
```

The receiver keeps seen IDs in memory because one process models one consumer in a test. A
real consumer needs a durable unique constraint on the webhook ID, written in the same
transaction as the side effect.

**Operational mitigation, sender side:** set `WEBHOOKS_DELIVERY_TIMEOUT_SECONDS` above the
consumer's normal acknowledgement latency. This reduces duplicate retries but cannot remove
them, because a network failure after processing produces the same situation.

## Related robustness: a crashed sender

`test_regression_crashed_worker_delivery_is_recovered_after_lease` sends `SIGKILL` to the
webhooks service while an attempt is in flight. The delivery row stays `in_progress` with a
lease (`WEBHOOKS_LEASE_SECONDS`). A restarted service re-claims it once the lease expires and
delivers it again; the idempotent consumer processes it once. Attempt 1 appears in the
`attempts` counter (incremented when claimed) but not in the history (the worker died before
recording it), and the history is honest about that.

## Verification

| Test | Shows |
|------|-------|
| `test_reproduce_naive_consumer_processes_one_event_three_times` | dead delivery with three timeouts; three processings of one `Webhook-Id`, all with the original correlation ID |
| `test_fix_idempotent_consumer_processes_once_and_delivery_succeeds` | retry then success; processed once; `webhook.duplicate_ignored` logged |
| `test_regression_crashed_worker_delivery_is_recovered_after_lease` | redelivery after a hard crash, no duplicate processing |
| `test_investigation_tools_show_attempt_history` | the attempt table and dead-letter listing used above |
| `tests/integration/test_webhooks.py` | backoff timing, `Retry-After`, permanent 4xx, dead-lettering, redrive, idempotent publish |
