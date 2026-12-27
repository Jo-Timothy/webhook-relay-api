import json
import logging
import uuid
from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from app.db import check_db_connection, insert_webhook_event
from app.logging_config import get_logger, log_event
from app.schemas import OrderPayload
from app.security import verify_hmac_signature

logger = get_logger("webhook_relay.api")

app = FastAPI(title="Webhook Relay API", version="1.0.0")


@app.get("/health")
def health_check():
    try:
        db_ok = check_db_connection()
    except Exception as exc:
        log_event(logger, logging.ERROR, "Health check database error", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        )

    if not db_ok:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connection failed",
        )

    return {"status": "ok", "database": "connected"}


@app.post("/webhooks/order")
async def receive_order(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    x_correlation_id: str | None = Header(default=None, alias="X-Correlation-ID"),
):
    correlation_id = (x_correlation_id or str(uuid.uuid4())).strip()

    # 1. Read raw bytes and enforce HMAC SHA-256 verification before any JSON parsing
    raw_body = await request.body()
    try:
        verify_hmac_signature(raw_body, x_signature)
    except HTTPException as exc:
        log_event(
            logger,
            logging.WARNING,
            "Webhook authentication rejected",
            correlation_id=correlation_id,
            http_status=exc.status_code,
            reason=exc.detail,
        )
        raise

    # 2. Validate payload with Pydantic v2
    try:
        payload = OrderPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        log_event(
            logger,
            logging.WARNING,
            "Webhook payload validation failed",
            correlation_id=correlation_id,
            http_status=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=json.loads(exc.json()),
        )

    # 3. Determine idempotency key (explicit header preferred; fallback to order_id)
    idempotency_key = (idempotency_key_header or f"order:{payload.order_id}").strip()
    if not idempotency_key:
        idempotency_key = f"order:{payload.order_id}"

    stored_payload = payload.model_dump(mode="json")
    stored_payload["currency"] = stored_payload["currency"].upper()
    stored_payload["correlation_id"] = correlation_id

    # 4. Atomic idempotent insert into PostgreSQL
    try:
        event_id = insert_webhook_event(
            idempotency_key=idempotency_key,
            event_type="order.created",
            payload=stored_payload,
        )
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "Failed to persist webhook event",
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to persist webhook event",
        )

    headers = {"X-Correlation-ID": correlation_id}

    if event_id is None:
        log_event(
            logger,
            logging.INFO,
            "Duplicate webhook ignored",
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            order_id=payload.order_id,
            http_status=status.HTTP_200_OK,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            headers=headers,
            content={
                "status": "duplicate",
                "idempotency_key": idempotency_key,
                "order_id": payload.order_id,
                "correlation_id": correlation_id,
            },
        )

    log_event(
        logger,
        logging.INFO,
        "Webhook accepted and queued",
        correlation_id=correlation_id,
        event_id=event_id,
        idempotency_key=idempotency_key,
        order_id=payload.order_id,
        http_status=status.HTTP_202_ACCEPTED,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        headers=headers,
        content={
            "status": "accepted",
            "event_id": event_id,
            "idempotency_key": idempotency_key,
            "order_id": payload.order_id,
            "amount": payload.amount,
            "currency": payload.currency.upper(),
            "correlation_id": correlation_id,
        },
    )
