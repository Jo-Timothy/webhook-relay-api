"""Live smoke-test helper for Webhook Relay API (local or HTTPS production URL).

Usage:
    python scripts/smoke_test.py --base-url http://127.0.0.1:8000
    python scripts/smoke_test.py --base-url https://webhook.yourdomain.com
"""

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from dotenv import load_dotenv
import httpx

# Allow running directly via `python scripts/smoke_test.py`
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.security import compute_hmac_signature


def run_smoke_tests(base_url: str) -> int:
    load_dotenv()
    secret = os.getenv("WEBHOOK_SECRET")
    if not secret:
        print("ERROR: WEBHOOK_SECRET is not set in .env or environment.", file=sys.stderr)
        return 1

    base = base_url.rstrip("/")
    webhook_url = f"{base}/webhooks/order"
    unique_suffix = uuid.uuid4().hex[:8]
    idem_key = f"smoke-{unique_suffix}"

    valid_body = json.dumps(
        {
            "order_id": f"ORD-SMOKE-{unique_suffix}",
            "customer_email": "smoke@example.com",
            "amount": 49.99,
            "currency": "USD",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    ).encode("utf-8")
    valid_sig = compute_hmac_signature(valid_body, secret)

    bad_payload = json.dumps(
        {
            "order_id": f"ORD-BAD-{unique_suffix}",
            "customer_email": "invalid-email",
            "amount": -10,
            "currency": "USD",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    ).encode("utf-8")
    bad_payload_sig = compute_hmac_signature(bad_payload, secret)

    failures = 0
    with httpx.Client(timeout=15.0) as client:
        # 1. Health check
        r_health = client.get(f"{base}/health")
        print(f"[1/5] GET /health              -> {r_health.status_code} {r_health.text}")
        if r_health.status_code != 200:
            failures += 1

        # 2. Invalid HMAC -> 401
        r_unauth = client.post(
            webhook_url,
            content=valid_body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": "invalid-signature",
                "Idempotency-Key": idem_key,
            },
        )
        print(f"[2/5] POST bad HMAC            -> {r_unauth.status_code} {r_unauth.text}")
        if r_unauth.status_code != 401:
            failures += 1

        # 3. Valid HMAC + invalid schema -> 422
        r_invalid = client.post(
            webhook_url,
            content=bad_payload,
            headers={
                "Content-Type": "application/json",
                "X-Signature": bad_payload_sig,
            },
        )
        print(f"[3/5] POST invalid payload     -> {r_invalid.status_code}")
        if r_invalid.status_code != 422:
            failures += 1

        # 4. Valid HMAC + valid payload -> 202 accepted
        r_ok = client.post(
            webhook_url,
            content=valid_body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": valid_sig,
                "Idempotency-Key": idem_key,
            },
        )
        print(f"[4/5] POST valid order         -> {r_ok.status_code} {r_ok.text}")
        if r_ok.status_code != 202:
            failures += 1

        # 5. Duplicate idempotency key -> 200 duplicate
        r_dup = client.post(
            webhook_url,
            content=valid_body,
            headers={
                "Content-Type": "application/json",
                "X-Signature": valid_sig,
                "Idempotency-Key": idem_key,
            },
        )
        print(f"[5/5] POST duplicate order     -> {r_dup.status_code} {r_dup.text}")
        if r_dup.status_code != 200 or r_dup.json().get("status") != "duplicate":
            failures += 1

    if failures:
        print(f"\nFAILED: {failures} check(s) did not pass.")
        return 1

    print("\nALL 5 LIVE SMOKE CHECKS PASSED.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test a running Webhook Relay API instance.")
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="Base URL of the API (e.g., http://127.0.0.1:8000 or https://webhook.example.com)",
    )
    args = parser.parse_args()
    raise SystemExit(run_smoke_tests(args.base_url))


if __name__ == "__main__":
    main()
