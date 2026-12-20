"""Database access for accounts, API keys and ingest events.

Every status change is one conditional UPDATE: `... WHERE id = %s AND status IN (<allowed
sources>)`. If another actor has already moved the row on, it matches nothing, changes
nothing and the function returns False/None. That is how a slow webhook can never undo a
worker's result (ARCHITECTURE §8). The allowed sources are the constants below; the
database trigger in migrations/001_init.sql is the backstop for any other change.

Functions take a psycopg connection and do not commit: the caller owns the transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.api_keys import generate_key, hash_key, key_prefix

# Allowed source statuses for each transition (ARCHITECTURE §8, §9).
QUEUE_FROM = ("received",)  # T2: enqueue confirmed
CLAIM_FROM = ("received", "queued", "processing", "failed")  # T3: worker claim
FAIL_FROM = ("processing",)  # T5: last allowed receive failed


@dataclass(frozen=True)
class ApiKey:
    id: UUID
    account_id: int
    name: str
    key_prefix: str


@dataclass(frozen=True)
class NewEvent:
    id: UUID
    receive_seq: int


@dataclass(frozen=True)
class ClaimedEvent:
    id: UUID
    receive_seq: int
    account_id: int
    payload: Any
    attempts: int  # including this claim


# --- accounts and keys -------------------------------------------------------


def ensure_account(conn: psycopg.Connection, account_id: int, name: str) -> None:
    """Create the account if it does not exist. An existing account is left unchanged."""
    conn.execute(
        "INSERT INTO accounts (account_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (account_id, name),
    )


def create_api_key(conn: psycopg.Connection, account_id: int, name: str) -> tuple[str, ApiKey]:
    """Store a new key's hash and return (the key itself, its record).

    The key is returned only here; it cannot be recovered from the database.
    """
    key = generate_key()
    row = conn.execute(
        """INSERT INTO api_keys (account_id, name, key_prefix, key_hash)
           VALUES (%s, %s, %s, %s) RETURNING id""",
        (account_id, name, key_prefix(key), hash_key(key)),
    ).fetchone()
    return key, ApiKey(row[0], account_id, name, key_prefix(key))


def find_active_key(conn: psycopg.Connection, key: str) -> ApiKey | None:
    """The unrevoked key with this value, looked up by hash; None if there is none."""
    row = conn.execute(
        """SELECT id, account_id, name, key_prefix FROM api_keys
           WHERE key_hash = %s AND revoked_at IS NULL""",
        (hash_key(key),),
    ).fetchone()
    return ApiKey(*row) if row else None


# --- ingest events -----------------------------------------------------------


def insert_event(
    conn: psycopg.Connection, api_key: ApiKey, payload: Any, payload_sha256: bytes
) -> NewEvent:
    """T1: save the raw payload as `received`. The account comes from the key, never the payload."""
    row = conn.execute(
        """INSERT INTO ingest_events (account_id, api_key_id, payload, payload_sha256)
           VALUES (%s, %s, %s, %s) RETURNING id, receive_seq""",
        (api_key.account_id, api_key.id, Jsonb(payload), payload_sha256),
    ).fetchone()
    return NewEvent(*row)


def mark_queued(conn: psycopg.Connection, event_id: UUID) -> bool:
    """T2: the SQS send was confirmed. False if the row has already moved on."""
    cur = conn.execute(
        """UPDATE ingest_events SET status = 'queued', enqueued_at = now()
           WHERE id = %s AND status = ANY(%s)""",
        (event_id, list(QUEUE_FROM)),
    )
    return cur.rowcount == 1


def claim(conn: psycopg.Connection, event_id: UUID) -> ClaimedEvent | None:
    """T3: take the event for processing and count the attempt.

    None if the event is unknown or already finished (a redelivered SQS message).

    A claim is NOT exclusive. An event already in `processing` can be claimed again: that
    is how a redelivered SQS message (worker crashed, visibility timeout expired) gets
    processed. So two workers can hold the same event at once. Each claim returns its own
    `attempts` number; pass it back to `mark_failed` (and, in Phase 4, check it in T4) so a
    stale worker from an earlier attempt cannot change a newer attempt's result. The
    attempt number is the fencing token.

    Each claim sets `processing_started_at`. `status_changed_at` does not move on a
    re-claim (the status stays `processing`), so stranded-processing checks must use
    `processing_started_at`.
    """
    row = conn.execute(
        """UPDATE ingest_events
           SET status = 'processing', attempts = attempts + 1, processing_started_at = now()
           WHERE id = %s AND status = ANY(%s)
           RETURNING id, receive_seq, account_id, payload, attempts""",
        (event_id, list(CLAIM_FROM)),
    ).fetchone()
    return ClaimedEvent(*row) if row else None


def mark_failed(
    conn: psycopg.Connection, event_id: UUID, error: dict[str, Any], *, attempt: int
) -> bool:
    """T5: give up after the last allowed receive. The error is appended to `errors`.

    Applies only if `attempt` (from this worker's `claim`) is still the latest attempt.
    False if the event has moved on or another worker has claimed it since.
    """
    cur = conn.execute(
        """UPDATE ingest_events
           SET status = 'failed', processed_at = now(), errors = errors || %s
           WHERE id = %s AND status = ANY(%s) AND attempts = %s""",
        (Jsonb([error]), event_id, list(FAIL_FROM), attempt),
    )
    return cur.rowcount == 1


def event_status(conn: psycopg.Connection, event_id: UUID) -> str | None:
    row = conn.execute("SELECT status FROM ingest_events WHERE id = %s", (event_id,)).fetchone()
    return row[0] if row else None


# --- status endpoint -----------------------------------------------------------


def get_ingestion(conn: psycopg.Connection, event_id: UUID, account_id: int) -> dict | None:
    """One event as the status endpoint needs it, or None if it does not exist IN THIS
    ACCOUNT. Another account's event and an unknown id look the same to the caller."""
    # A single statement gives both reads the same MVCC snapshot.
    cur = conn.execute(
        """SELECT e.id, e.status, e.received_at, e.status_changed_at, e.attempts,
                  e.sensor_outcome, e.location_outcome, e.errors, e.warnings,
                  e.sensor_data, e.location_data, e.probe_temperature, e.shipment_id,
                  e.public_shipment_id,
                  COALESCE((
                    SELECT jsonb_agg(jsonb_build_object(
                      'part', c.part, 'kept_ingest_event_id', c.kept_ingest_event_id,
                      'losing_ingest_event_id', c.losing_ingest_event_id,
                      'differences', c.differences,
                      'detected_at', to_char(c.detected_at AT TIME ZONE 'UTC',
                                            'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
                    ) ORDER BY c.id)
                    FROM reading_conflicts c WHERE c.account_id = e.account_id
                      AND e.id IN (c.kept_ingest_event_id, c.losing_ingest_event_id)
                  ), '[]'::jsonb) AS conflicts
           FROM ingest_events e WHERE e.id = %s AND e.account_id = %s""",
        (event_id, account_id),
    )
    row = cur.fetchone()
    return dict(zip([c.name for c in cur.description], row, strict=True)) if row else None
