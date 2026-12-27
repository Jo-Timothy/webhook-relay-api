import hashlib
import hmac
import os
from dotenv import load_dotenv
from fastapi import HTTPException, status

load_dotenv()


def compute_hmac_signature(raw_body: bytes, secret: str) -> str:
    return hmac.new(
        key=secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()


def verify_hmac_signature(raw_body: bytes, signature_header: str | None) -> None:
    secret = os.getenv("WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="WEBHOOK_SECRET is not configured on the server",
        )

    if not signature_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Signature header",
        )

    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:]

    expected = compute_hmac_signature(raw_body, secret)

    if not hmac.compare_digest(expected, provided):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )
