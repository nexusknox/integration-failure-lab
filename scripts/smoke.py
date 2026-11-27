"""End-to-end smoke test against a running stack (Docker Compose or local processes).

    python scripts/smoke.py                       # Compose defaults on 127.0.0.1
    python scripts/smoke.py --gateway http://127.0.0.1:8000 --webhooks ... --receiver ...

Checks: every service is ready; a user created through the gateway produces a signed webhook
that the receiver processes, carrying the original correlation ID. Exits non-zero on failure.
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid

import httpx


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--webhooks", default="http://127.0.0.1:8003")
    parser.add_argument("--receiver", default="http://127.0.0.1:8004")
    parser.add_argument(
        "--receiver-url-from-webhooks",
        default="http://receiver:8004/webhooks",
        help="subscription URL as the webhooks service resolves it (Compose service name)",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    http = httpx.Client(timeout=10, trust_env=False)
    correlation_id = f"smoke-{uuid.uuid4().hex[:8]}"
    email = f"{correlation_id}@example.com"

    def step(name: str) -> None:
        print(f"[smoke] {name}", flush=True)

    step("readiness")
    for name, url in {
        "gateway": args.gateway,
        "webhooks": args.webhooks,
        "receiver": args.receiver,
    }.items():
        resp = http.get(f"{url}/health/ready")
        if resp.status_code != 200:
            print(f"[smoke] FAIL {name} not ready: {resp.text}", file=sys.stderr)
            return 1

    step("subscribe receiver")
    resp = http.post(
        f"{args.webhooks}/subscriptions",
        json={"url": args.receiver_url_from_webhooks, "event_types": ["user.created"]},
    )
    resp.raise_for_status()

    step("register, log in, create user")
    username = f"smoke_{uuid.uuid4().hex[:8]}"
    password = f"smoke-{uuid.uuid4().hex}"  # throwaway account for this run
    http.post(
        f"{args.gateway}/api/auth/register", json={"username": username, "password": password}
    ).raise_for_status()
    token = http.post(
        f"{args.gateway}/api/auth/token", json={"username": username, "password": password}
    ).json()["access_token"]
    created = http.post(
        f"{args.gateway}/api/users",
        json={"email": email, "full_name": "Smoke Test"},
        headers={"Authorization": f"Bearer {token}", "X-Correlation-ID": correlation_id},
    )
    if created.status_code != 201:
        print(f"[smoke] FAIL create user: {created.status_code} {created.text}", file=sys.stderr)
        return 1

    step("wait for webhook at receiver")
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        processed = http.get(f"{args.receiver}/webhooks/received").json()["processed"]
        match = [p for p in processed if (p.get("data") or {}).get("email") == email]
        if match:
            if match[0]["correlation_id"] != correlation_id:
                print(f"[smoke] FAIL correlation ID lost: {match[0]}", file=sys.stderr)
                return 1
            step(f"OK: webhook {match[0]['webhook_id']} processed with {correlation_id}")
            return 0
        time.sleep(0.5)
    print("[smoke] FAIL webhook not received in time", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
