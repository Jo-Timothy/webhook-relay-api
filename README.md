# Webhook Relay API

A production-hardened webhook ingestion and reliable delivery microservice built with **FastAPI**, **Pydantic v2**, and **PostgreSQL**.

## Problem Statement

Naive webhook endpoints fail in production in four predictable ways:

1. **Spoofed or tampered requests** — anyone who discovers the endpoint URL can inject fake orders.
2. **Duplicate side effects** — payment gateways and SaaS providers retry webhooks whenever responses are slow, creating duplicate orders or double charges.
3. **Lost events during downstream outages** — running forwarding logic inside in-memory background tasks drops events if the downstream API returns `5xx` or the server restarts.
4. **Silent failures** — failed deliveries disappear with no audit trail or replay mechanism.

**Webhook Relay API** solves all four by decoupling **authenticated, idempotent ingestion** from **persistent PostgreSQL-backed background delivery** with exponential backoff retries and a **Dead-Letter Queue (DLQ)**.

---

## Architecture

```mermaid
flowchart LR
    Sender["Webhook Sender"] -->|"POST /webhooks/order + X-Signature + Idempotency-Key"| Edge["Cloudflare Tunnel (HTTPS)"]
    Edge --> API["FastAPI API (127.0.0.1:8000)"]
    API -->|"1. Verify HMAC SHA-256 (raw body)"| Sec["app/security.py"]
    API -->|"2. Validate Schema"| Sch["app/schemas.py"]
    API -->|"3. INSERT ON CONFLICT DO NOTHING"| DB[("PostgreSQL: webhook_events")]
    Worker["Persistent Worker (app/worker.py)"] -->|"Poll due pending rows (FOR UPDATE SKIP LOCKED)"| DB
    Worker -->|"POST via httpx (retry backoff 2s / 4s / 8s)"| Downstream["Downstream Target API"]
    Worker -->|"After 3 failed attempts"| DLQ[("PostgreSQL: dead_letter_queue")]
```

---

## Core Features

- **Strict HMAC SHA-256 Verification (`app/security.py`)**: Computes signatures over raw request bytes (`await request.body()`) before JSON parsing and compares digests with `hmac.compare_digest` (rejects missing/invalid/tampered payloads with `401 Unauthorized`).
- **Pydantic v2 Payload Validation (`app/schemas.py`)**: Enforces valid order IDs, email addresses, positive amounts (`amount > 0`), 3-letter currency codes, and ISO timestamps (rejects malformed data with `422 Unprocessable Content`).
- **Atomic PostgreSQL Idempotency (`app/db.py`)**: Persists events with `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING id`. Duplicate keys return `200 OK` (`{"status": "duplicate"}`) without creating duplicate rows or raising `500`.
- **Persistent Retry Worker & Dead-Letter Queue (`app/worker.py`)**: Runs as an independent process, claims due events safely with `FOR UPDATE SKIP LOCKED`, retries failures with exponential backoff (`2s`, `4s`, `8s`, configurable), and moves permanently failed events (after 3 attempts) into `dead_letter_queue` with `last_error`.
- **Structured JSON Logging (`app/logging_config.py`)**: Emits machine-readable JSON logs tagged with `correlation_id` while automatically redacting sensitive keys (`secret`, `password`, `token`, `api_key`, `signature`).

---

## Project Structure

```text
webhook-relay-api/
├── app/
│   ├── __init__.py
│   ├── main.py             # FastAPI routes (/health, /webhooks/order)
│   ├── schemas.py          # Pydantic v2 OrderPayload schema
│   ├── security.py         # HMAC SHA-256 raw-body signature verification
│   ├── db.py               # PostgreSQL persistence & SKIP LOCKED worker queries
│   ├── worker.py           # Persistent background worker with exponential backoff & DLQ
│   └── logging_config.py   # Structured JSON logger with secret redaction
├── sql/
│   └── schema.sql          # PostgreSQL DDL for webhook_events & dead_letter_queue
├── scripts/
│   └── smoke_test.py       # End-to-end smoke test for local or live HTTPS URLs
├── tests/
│   └── test_webhook.py     # Automated pytest suite (8 test cases)
├── ecosystem.config.cjs    # PM2 process config (API + worker) for Linux VPS
├── pyproject.toml          # Pytest configuration
├── requirements.txt        # Pinned Python dependencies
├── .env.example            # Safe environment variable template
└── README.md
```

---

## Local Setup

### 1. Create a virtual environment and install dependencies

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Generate a strong random `WEBHOOK_SECRET`:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Update `.env` with your PostgreSQL/Supabase `DATABASE_URL`, `WEBHOOK_SECRET`, and `DOWNSTREAM_URL`.

### 3. Apply PostgreSQL schema

Run [sql/schema.sql](sql/schema.sql) against your PostgreSQL or Supabase SQL Editor to create `webhook_events` and `dead_letter_queue`.

Verify database connectivity:

```bash
python -m app.db
```

---

## Running Locally

Start the API server and worker in **two separate terminals**:

**Terminal 1 — FastAPI server**

```bash
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

**Terminal 2 — Persistent retry worker**

```bash
python -m app.worker
```

---

## Running Automated Tests

The test suite runs completely isolated (no external database pollution) and verifies all 5 mandatory production guarantees plus recovery, health checks, and log redaction:

```bash
pytest -v
```

Covered scenarios:

1. Valid signed payload → `202 Accepted`
2. Malformed JSON or schema violation → `422 Unprocessable Content`
3. Missing, wrong, or body-tampered HMAC signature → `401 Unauthorized`
4. Duplicate `Idempotency-Key` → `200 OK` (`status: "duplicate"`) with 1 DB row
5. Downstream failing 3 consecutive times → status `failed` + inserted into `dead_letter_queue`
6. Transient downstream failure followed by `200` → retried and marked `done`
7. `GET /health` database readiness check → `200 OK`
8. Structured JSON logging with `correlation_id` and secret redaction

---

## Manual Testing & Live Smoke Test

### Run the automated smoke-test script

Against local server or a live HTTPS deployment:

```bash
python scripts/smoke_test.py --base-url http://127.0.0.1:8000
# Or against your live Cloudflare Tunnel URL:
python scripts/smoke_test.py --base-url https://webhook.yourdomain.com
```

### Example `curl` commands (Linux / macOS / Git Bash)

```bash
# 1. Health check
curl -i https://webhook.yourdomain.com/health

# 2. Reject spoofed signature (HTTP 401)
curl -i -X POST https://webhook.yourdomain.com/webhooks/order \
  -H "Content-Type: application/json" \
  -H "X-Signature: invalid" \
  -d '{"order_id":"ORD-1","customer_email":"a@example.com","amount":50,"currency":"USD","created_at":"2026-12-27T10:00:00Z"}'

# 3. Signed request (HTTP 202 first time, HTTP 200 duplicate second time)
BODY='{"order_id":"ORD-100","customer_email":"buyer@example.com","amount":125.0,"currency":"USD","created_at":"2026-12-27T10:00:00Z"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $2}')

curl -i -X POST https://webhook.yourdomain.com/webhooks/order \
  -H "Content-Type: application/json" \
  -H "X-Signature: $SIG" \
  -H "Idempotency-Key: order-100" \
  -d "$BODY"
```

---

## Production Deployment (Linux VPS + PM2 + Cloudflare Tunnel)

### 1. Run API & Worker with PM2

The API intentionally binds only to `127.0.0.1:8000` so it is never directly exposed to the public internet:

```bash
pm2 start ecosystem.config.cjs
pm2 save
pm2 startup
pm2 status
```

Inspect structured JSON logs:

```bash
pm2 logs webhook-relay-api --lines 50
pm2 logs webhook-relay-worker --lines 50
```

### 2. Expose HTTPS securely via Cloudflare Tunnel

Install `cloudflared` on the VPS, authenticate, create a tunnel pointing to `http://127.0.0.1:8000`, and route your DNS hostname:

```bash
cloudflared tunnel login
cloudflared tunnel create webhook-relay
cloudflared tunnel route dns webhook-relay webhook.yourdomain.com
```

Example `/etc/cloudflared/config.yml`:

```yaml
tunnel: <TUNNEL_UUID>
credentials-file: /root/.cloudflared/<TUNNEL_UUID>.json

ingress:
  - hostname: webhook.yourdomain.com
    service: http://127.0.0.1:8000
  - service: http_status:404
```

Start as a system service:

```bash
sudo cloudflared service install
sudo systemctl enable --now cloudflared
```

### 3. Verify live HTTPS endpoint

```bash
python scripts/smoke_test.py --base-url https://webhook.yourdomain.com
```
