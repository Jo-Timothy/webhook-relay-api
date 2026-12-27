import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
import httpx
import pytest
from fastapi.testclient import TestClient
from app import db, main, worker
from app.logging_config import JsonFormatter
from app.security import compute_hmac_signature

TEST_SECRET = "test-super-secret-webhook-key-2026"


class InMemoryWebhookDB:
    """Deterministic in-memory stand-in for PostgreSQL tables used by unit/integration tests."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.dlq: list[dict[str, Any]] = []
        self.retry_delays: list[float] = []
        self._event_seq = 0
        self._dlq_seq = 0

    def check_db_connection(self) -> bool:
        return True

    def insert_webhook_event(
        self,
        idempotency_key: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int | None:
        if any(e["idempotency_key"] == idempotency_key for e in self.events):
            return None
        self._event_seq += 1
        now = datetime.now(timezone.utc)
        self.events.append(
            {
                "id": self._event_seq,
                "idempotency_key": idempotency_key,
                "event_type": event_type,
                "payload": payload,
                "status": "pending",
                "attempts": 0,
                "next_retry_at": now,
                "created_at": now,
            }
        )
        return self._event_seq

    def claim_next_pending_event(self, *, ignore_schedule: bool = True) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        for event in self.events:
            due = ignore_schedule or event["next_retry_at"] <= now
            if event["status"] == "pending" and due:
                event["status"] = "processing"
                return dict(event)
        return None

    def mark_event_done(self, event_id: int, attempts: int) -> None:
        for event in self.events:
            if event["id"] == event_id:
                event["status"] = "done"
                event["attempts"] = attempts
                return

    def schedule_event_retry(self, event_id: int, attempts: int, backoff_seconds: float) -> None:
        self.retry_delays.append(backoff_seconds)
        for event in self.events:
            if event["id"] == event_id:
                event["status"] = "pending"
                event["attempts"] = attempts
                event["next_retry_at"] = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds)
                return

    def move_event_to_dlq(
        self,
        event_id: int,
        attempts: int,
        last_error: str,
        payload: dict[str, Any],
    ) -> int:
        for event in self.events:
            if event["id"] == event_id:
                event["status"] = "failed"
                event["attempts"] = attempts
                break
        self._dlq_seq += 1
        self.dlq.append(
            {
                "id": self._dlq_seq,
                "event_id": event_id,
                "last_error": last_error,
                "payload": payload,
                "failed_at": datetime.now(timezone.utc),
            }
        )
        return self._dlq_seq


@pytest.fixture()
def fake_db(monkeypatch: pytest.MonkeyPatch) -> InMemoryWebhookDB:
    store = InMemoryWebhookDB()
    monkeypatch.setenv("WEBHOOK_SECRET", TEST_SECRET)
    monkeypatch.setenv("DOWNSTREAM_URL", "https://downstream.example.test/orders")
    monkeypatch.setattr(main, "check_db_connection", store.check_db_connection)
    monkeypatch.setattr(main, "insert_webhook_event", store.insert_webhook_event)
    monkeypatch.setattr(db, "claim_next_pending_event", store.claim_next_pending_event)
    monkeypatch.setattr(db, "mark_event_done", store.mark_event_done)
    monkeypatch.setattr(db, "schedule_event_retry", store.schedule_event_retry)
    monkeypatch.setattr(db, "move_event_to_dlq", store.move_event_to_dlq)
    return store


@pytest.fixture()
def client(fake_db: InMemoryWebhookDB) -> TestClient:
    return TestClient(main.app)


def _signed_headers(raw_body: bytes, *, idempotency_key: str | None = None, secret: str = TEST_SECRET) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-Signature": compute_hmac_signature(raw_body, secret),
    }
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _sample_order_bytes(order_id: str = "ORD-1001") -> bytes:
    return json.dumps(
        {
            "order_id": order_id,
            "customer_email": "buyer@example.com",
            "amount": 199.95,
            "currency": "usd",
            "created_at": "2026-12-27T10:00:00Z",
        }
    ).encode("utf-8")


# 1. Valid webhook -> 202
def test_valid_webhook_returns_202(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    raw = _sample_order_bytes("ORD-202")
    resp = client.post(
        "/webhooks/order",
        content=raw,
        headers=_signed_headers(raw, idempotency_key="idem-202"),
    )

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["event_id"] == 1
    assert body["idempotency_key"] == "idem-202"
    assert body["currency"] == "USD"
    assert "X-Correlation-ID" in resp.headers
    assert len(fake_db.events) == 1
    assert fake_db.events[0]["status"] == "pending"


# 2. Malformed JSON / invalid schema -> 422
def test_invalid_json_and_schema_returns_422(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    bad_schema_raw = json.dumps(
        {
            "order_id": "ORD-BAD",
            "customer_email": "not-an-email",
            "amount": -25,
            "currency": "USD",
            "created_at": "2026-12-27T10:00:00Z",
        }
    ).encode("utf-8")
    resp_schema = client.post(
        "/webhooks/order",
        content=bad_schema_raw,
        headers=_signed_headers(bad_schema_raw),
    )
    assert resp_schema.status_code == 422

    broken_json_raw = b"{not valid json"
    resp_json = client.post(
        "/webhooks/order",
        content=broken_json_raw,
        headers=_signed_headers(broken_json_raw),
    )
    assert resp_json.status_code == 422
    assert len(fake_db.events) == 0


# 3. Missing, wrong, or tampered HMAC -> 401
def test_invalid_or_missing_hmac_returns_401(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    raw = _sample_order_bytes("ORD-401")

    # Missing header
    resp_missing = client.post(
        "/webhooks/order",
        content=raw,
        headers={"Content-Type": "application/json"},
    )
    assert resp_missing.status_code == 401

    # Wrong signature
    resp_wrong = client.post(
        "/webhooks/order",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": "deadbeef"},
    )
    assert resp_wrong.status_code == 401

    # Body tampered by 1 trailing space after signing
    valid_sig = compute_hmac_signature(raw, TEST_SECRET)
    resp_tampered = client.post(
        "/webhooks/order",
        content=raw + b" ",
        headers={"Content-Type": "application/json", "X-Signature": valid_sig},
    )
    assert resp_tampered.status_code == 401
    assert len(fake_db.events) == 0


# 4. Duplicate idempotency key -> 200 duplicate (no duplicate row)
def test_duplicate_idempotency_key_returns_200(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    raw = _sample_order_bytes("ORD-DUP")
    headers = _signed_headers(raw, idempotency_key="idem-dup-001")

    first = client.post("/webhooks/order", content=raw, headers=headers)
    second = client.post("/webhooks/order", content=raw, headers=headers)

    assert first.status_code == 202
    assert first.json()["status"] == "accepted"

    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert second.json()["idempotency_key"] == "idem-dup-001"
    assert len(fake_db.events) == 1


# 5. Failing downstream 3 times -> moves to dead_letter_queue
def test_worker_retries_3_times_and_moves_to_dlq(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    raw = _sample_order_bytes("ORD-DLQ")
    ingest = client.post(
        "/webhooks/order",
        content=raw,
        headers=_signed_headers(raw, idempotency_key="idem-dlq-001"),
    )
    assert ingest.status_code == 202

    call_count = 0

    def always_fail(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(500, text="downstream internal error")

    transport = httpx.MockTransport(always_fail)
    with httpx.Client(transport=transport) as mock_client:
        out1 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)
        out2 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)
        out3 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)
        out4 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)

    assert (out1, out2, out3, out4) == ("retry", "retry", "failed", None)
    assert call_count == 3
    assert fake_db.retry_delays == [2.0, 4.0]
    assert fake_db.events[0]["status"] == "failed"
    assert fake_db.events[0]["attempts"] == 3
    assert len(fake_db.dlq) == 1
    assert fake_db.dlq[0]["event_id"] == 1
    assert "HTTP 500" in fake_db.dlq[0]["last_error"]


# Bonus 6. Transient failure followed by recovery -> marked done
def test_worker_succeeds_on_retry_and_marks_done(client: TestClient, fake_db: InMemoryWebhookDB) -> None:
    raw = _sample_order_bytes("ORD-RECOVER")
    assert client.post(
        "/webhooks/order",
        content=raw,
        headers=_signed_headers(raw, idempotency_key="idem-recover-001"),
    ).status_code == 202

    responses = [
        httpx.Response(503, text="temporary overload"),
        httpx.Response(200, json={"ok": True}),
    ]

    def flaky_downstream(_request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    transport = httpx.MockTransport(flaky_downstream)
    with httpx.Client(transport=transport) as mock_client:
        out1 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)
        out2 = worker.process_one_event(client=mock_client, max_attempts=3, base_backoff=2.0)

    assert (out1, out2) == ("retry", "done")
    assert fake_db.events[0]["status"] == "done"
    assert fake_db.events[0]["attempts"] == 2
    assert len(fake_db.dlq) == 0


# Bonus 7. Health endpoint check
def test_health_endpoint_returns_200(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "connected"}


# Bonus 8. Structured JSON logging includes correlation_id and redacts secrets
def test_json_logs_include_correlation_id_and_redact_secrets() -> None:
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="webhook_relay.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Testing redaction",
        args=(),
        exc_info=None,
    )
    record.extra_fields = {
        "correlation_id": "corr-123",
        "webhook_secret": "super-secret-value",
        "api_key": "sk-live-12345",
        "order_id": "ORD-999",
    }

    parsed = json.loads(formatter.format(record))
    assert parsed["correlation_id"] == "corr-123"
    assert parsed["order_id"] == "ORD-999"
    assert parsed["webhook_secret"] == "[REDACTED]"
    assert parsed["api_key"] == "[REDACTED]"
    assert "super-secret-value" not in json.dumps(parsed)
    assert "sk-live-12345" not in json.dumps(parsed)
