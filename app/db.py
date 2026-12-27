import os
from typing import Any
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

load_dotenv()


def get_connection() -> psycopg.Connection:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not set in environment or .env")
    # prepare_threshold=None ensures compatibility with Supabase/PgBouncer transaction pooling
    return psycopg.connect(database_url, prepare_threshold=None)


def check_db_connection() -> bool:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
            result = cur.fetchone()
            return result == (1,)


def insert_webhook_event(
    idempotency_key: str,
    event_type: str,
    payload: dict[str, Any],
) -> int | None:
    """Insert a webhook event idempotently.

    Returns the new event id if inserted, or None if the idempotency_key already exists.
    """
    sql = """
        INSERT INTO webhook_events (idempotency_key, event_type, payload, status)
        VALUES (%s, %s, %s, 'pending')
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (idempotency_key, event_type, Jsonb(payload)))
            row = cur.fetchone()
            return int(row[0]) if row else None


def claim_next_pending_event() -> dict[str, Any] | None:
    """Atomically claim one due pending event for processing using SKIP LOCKED."""
    sql = """
        WITH next_event AS (
            SELECT id
            FROM webhook_events
            WHERE status = 'pending'
              AND next_retry_at <= NOW()
            ORDER BY created_at ASC
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        UPDATE webhook_events w
        SET status = 'processing'
        FROM next_event
        WHERE w.id = next_event.id
        RETURNING w.id, w.idempotency_key, w.event_type, w.payload, w.status, w.attempts, w.next_retry_at, w.created_at;
    """
    with get_connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql)
            row = cur.fetchone()
            return dict(row) if row else None


def mark_event_done(event_id: int, attempts: int) -> None:
    sql = """
        UPDATE webhook_events
        SET status = 'done',
            attempts = %s
        WHERE id = %s;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (attempts, event_id))


def schedule_event_retry(event_id: int, attempts: int, backoff_seconds: float) -> None:
    sql = """
        UPDATE webhook_events
        SET status = 'pending',
            attempts = %s,
            next_retry_at = NOW() + (%s * INTERVAL '1 second')
        WHERE id = %s;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (attempts, backoff_seconds, event_id))


def move_event_to_dlq(
    event_id: int,
    attempts: int,
    last_error: str,
    payload: dict[str, Any],
) -> int:
    """Mark event as permanently failed and insert an audit record into dead_letter_queue."""
    update_sql = """
        UPDATE webhook_events
        SET status = 'failed',
            attempts = %s
        WHERE id = %s;
    """
    insert_dlq_sql = """
        INSERT INTO dead_letter_queue (event_id, last_error, payload)
        VALUES (%s, %s, %s)
        RETURNING id;
    """
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(update_sql, (attempts, event_id))
            cur.execute(insert_dlq_sql, (event_id, last_error[:2000], Jsonb(payload)))
            row = cur.fetchone()
            return int(row[0])


if __name__ == "__main__":
    ok = check_db_connection()
    print("Koneksi DB berhasil!" if ok else "Koneksi DB gagal.")
