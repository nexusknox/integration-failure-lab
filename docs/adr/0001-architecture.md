# ADR-0001: Service topology and boundaries

- Status: Accepted
- Date: 2026-11-27

## Context

The lab exists to reproduce integration failures, so the failures have to come from real
interactions between real processes: real HTTP between services, a real PostgreSQL server,
real timeouts. A single process with mocked collaborators would only show what the mock was
told to do. The system also has to stay small enough for one person to read in an afternoon
and to explain in an interview.

## Decision

Five services, each a separate OS process (and a separate container under Docker Compose),
built from one Python package (`ifl`) with a small shared layer:

| Service    | Owns                                   | Talks to                     |
|------------|----------------------------------------|------------------------------|
| `gateway`  | nothing persistent                     | `auth`, `users`              |
| `auth`     | `auth` database: credentials, tokens   | PostgreSQL                   |
| `users`    | `users` database: user profiles        | PostgreSQL, `webhooks`       |
| `webhooks` | `webhooks` database: subscriptions, deliveries, attempts | PostgreSQL, subscriber URLs |
| `receiver` | in-memory record of processed events   | nothing (it is a downstream) |

Choices inside that topology:

1. **Database per service on one PostgreSQL server.** Each service connects only to its own
   database, so a cross-service join is impossible rather than merely discouraged. One server
   keeps the Compose file and the test harness small.
2. **Opaque bearer tokens checked by introspection.** `auth` issues random tokens and stores
   only an HMAC-SHA256 of each one, keyed with a server-side pepper. The gateway calls
   `POST /auth/introspect` on every request. Expiry is evaluated with the database clock
   (`expires_at > now()`), so app-server clock skew cannot make a token live longer or shorter
   than intended. Trade-off: one extra network hop per request and a hard dependency on
   `auth`. JWTs with local verification would remove the hop but require key distribution and
   make revocation harder. For a lab whose purpose is to make dependencies visible, the hop is
   a feature.
3. **Plain SQL migrations with a tiny runner.** Each service applies its own numbered `.sql`
   files under a PostgreSQL advisory lock, so two replicas starting together cannot apply the
   same migration twice. Alembic would add model-autogeneration machinery the schemas do not
   need.
4. **Services start even when PostgreSQL is down.** Migrations retry in the background;
   readiness reports `not_ready` with the reason until they succeed, and requests fail fast
   with `503 dependency_unavailable`. A service that crash-loops on a missing database hides
   the diagnosis behind restart noise.
5. **Configuration is validated before the server starts.** Missing or invalid environment
   variables stop the process with exit code 78 (`EX_CONFIG`) and a structured error that
   names each variable without echoing values.
6. **Webhook delivery is at-least-once.** Deliveries are rows claimed with
   `FOR UPDATE SKIP LOCKED` and a lease, retried with capped exponential backoff and jitter,
   and parked as `dead` after the attempt limit. Exactly-once *processing* is the consumer's
   job, using the `Webhook-Id` header; the `receiver` service demonstrates both a naive and an
   idempotent consumer.
7. **Correlation IDs everywhere.** Every inbound request gets an `X-Correlation-ID` (accepted
   if it matches a strict pattern, otherwise generated). It is attached to every log line and
   error body, forwarded on outbound HTTP calls, and stored with webhook deliveries so a trace
   continues from the API request into background delivery.

## Consequences

- Tests start real processes and a throwaway PostgreSQL cluster, so the integration suite is
  slower than a mocked one (seconds, not milliseconds) but exercises real failure modes.
- Internal endpoints (`/auth/introspect`, `/events`, `/subscriptions`) carry no service-to-service
  authentication. Compose binds every service port to `127.0.0.1` only, so they are reachable
  from the developer's machine for investigation but not from the network. This is a
  documented limitation of a lab, not a production design: production would expose only the
  gateway and authenticate service-to-service calls (mTLS or signed service tokens).
- `users` publishes events with a best-effort HTTP call after its transaction commits. If
  `webhooks` is down the event is lost (a dual-write problem). A transactional outbox is the
  known fix and is listed as future work rather than implemented.
