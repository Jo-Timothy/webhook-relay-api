import logging
import os
import signal
import time
import uuid
from typing import Any
from dotenv import load_dotenv
import httpx
from app import db
from app.logging_config import get_logger, log_event

load_dotenv()

logger = get_logger("webhook_relay.worker")


def compute_backoff_seconds(attempt: int, base_seconds: float = 2.0) -> float:
    """Compute exponential backoff delay: 2s, 4s, 8s, ... for attempt 1, 2, 3, ..."""
    return base_seconds * (2 ** max(attempt - 1, 0))


def deliver_event(
    event: dict[str, Any],
    downstream_url: str,
    client: httpx.Client,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    if not downstream_url:
        return False, "DOWNSTREAM_URL is not configured"

    payload = event.get("payload") or {}
    correlation_id = payload.get("correlation_id") or str(uuid.uuid4())
    headers = {
        "Content-Type": "application/json",
        "Idempotency-Key": str(event["idempotency_key"]),
        "X-Event-Type": str(event["event_type"]),
        "X-Correlation-ID": str(correlation_id),
    }

    try:
        response = client.post(
            downstream_url,
            json=payload,
            headers=headers,
            timeout=timeout,
        )
        if 200 <= response.status_code < 300:
            return True, None
        body_preview = response.text[:300]
        return False, f"HTTP {response.status_code}: {body_preview}"
    except httpx.TimeoutException as exc:
        return False, f"Timeout error: {exc}"
    except httpx.HTTPError as exc:
        return False, f"HTTP transport error: {exc}"
    except Exception as exc:
        return False, f"Unexpected delivery error: {exc}"


def process_one_event(
    *,
    client: httpx.Client | None = None,
    downstream_url: str | None = None,
    max_attempts: int | None = None,
    base_backoff: float | None = None,
    timeout: float | None = None,
) -> str | None:
    """Claim and process a single due webhook event.

    Returns:
        - "done" if delivered successfully
        - "retry" if failed and scheduled for exponential backoff retry
        - "failed" if max attempts reached and moved to dead_letter_queue
        - None if no due pending events exist
    """
    event = db.claim_next_pending_event()
    if not event:
        return None

    target_url = downstream_url if downstream_url is not None else os.getenv("DOWNSTREAM_URL", "")
    limit = max_attempts if max_attempts is not None else int(os.getenv("WORKER_MAX_ATTEMPTS", "3"))
    backoff_base = (
        base_backoff
        if base_backoff is not None
        else float(os.getenv("WORKER_BASE_BACKOFF_SECONDS", "2"))
    )
    req_timeout = (
        timeout
        if timeout is not None
        else float(os.getenv("DOWNSTREAM_TIMEOUT_SECONDS", "10"))
    )

    event_id = int(event["id"])
    attempt = int(event["attempts"]) + 1
    payload = event.get("payload") or {}
    correlation_id = payload.get("correlation_id") or str(uuid.uuid4())

    owns_client = client is None
    http_client = client or httpx.Client()
    try:
        ok, error_msg = deliver_event(
            event=event,
            downstream_url=target_url,
            client=http_client,
            timeout=req_timeout,
        )
    finally:
        if owns_client:
            http_client.close()

    if ok:
        db.mark_event_done(event_id, attempt)
        log_event(
            logger,
            logging.INFO,
            "Webhook delivered successfully",
            correlation_id=correlation_id,
            event_id=event_id,
            idempotency_key=event["idempotency_key"],
            attempt=attempt,
            status="done",
        )
        return "done"

    last_error = error_msg or "Unknown delivery error"
    if attempt >= limit:
        dlq_id = db.move_event_to_dlq(
            event_id=event_id,
            attempts=attempt,
            last_error=last_error,
            payload=payload,
        )
        log_event(
            logger,
            logging.ERROR,
            "Webhook permanently failed and moved to dead_letter_queue",
            correlation_id=correlation_id,
            event_id=event_id,
            dlq_id=dlq_id,
            idempotency_key=event["idempotency_key"],
            attempt=attempt,
            status="failed",
            last_error=last_error,
        )
        return "failed"

    delay = compute_backoff_seconds(attempt, backoff_base)
    db.schedule_event_retry(event_id, attempt, delay)
    log_event(
        logger,
        logging.WARNING,
        "Webhook delivery failed; scheduled exponential backoff retry",
        correlation_id=correlation_id,
        event_id=event_id,
        idempotency_key=event["idempotency_key"],
        attempt=attempt,
        next_retry_in_seconds=delay,
        status="pending",
        last_error=last_error,
    )
    return "retry"


def run_worker() -> None:
    poll_interval = float(os.getenv("WORKER_POLL_INTERVAL_SECONDS", "1.0"))
    running = True

    def _stop_handler(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop_handler)
    signal.signal(signal.SIGTERM, _stop_handler)

    log_event(
        logger,
        logging.INFO,
        "Webhook relay worker started",
        poll_interval_seconds=poll_interval,
        max_attempts=int(os.getenv("WORKER_MAX_ATTEMPTS", "3")),
        base_backoff_seconds=float(os.getenv("WORKER_BASE_BACKOFF_SECONDS", "2")),
    )

    with httpx.Client() as client:
        while running:
            try:
                outcome = process_one_event(client=client)
                if outcome is None:
                    time.sleep(poll_interval)
            except Exception as exc:
                log_event(
                    logger,
                    logging.ERROR,
                    "Worker loop error",
                    error=str(exc),
                )
                time.sleep(poll_interval)

    log_event(logger, logging.INFO, "Webhook relay worker stopped cleanly")


if __name__ == "__main__":
    run_worker()
