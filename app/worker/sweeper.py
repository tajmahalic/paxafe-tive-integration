"""Recover durable events whose queue delivery was never confirmed or went stale."""

import logging
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from psycopg.types.json import Jsonb

from app.messaging.sqs import message_body

MAX_PROCESSING_ATTEMPTS = 10
log = logging.getLogger(__name__)


def sweep(pool, sqs, queue_url: str, *, limit: int = 10) -> int:
    """Process one locked candidate per transaction. Try each candidate once per pass."""
    seen: list[UUID] = []
    for _ in range(limit):
        with pool.connection() as conn:
            row = conn.execute(
                """SELECT id, status, attempts FROM ingest_events
                   WHERE id <> ALL(%s::uuid[]) AND (
                     (status = 'received' AND received_at < now() - interval '2 minutes') OR
                     (status = 'queued' AND enqueued_at < now() - interval '15 minutes') OR
                     (status = 'processing'
                       AND processing_started_at < now() - interval '15 minutes')
                   ) ORDER BY receive_seq LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (seen,),
            ).fetchone()
            if row is None:
                break
            event_id, status, attempts = row
            seen.append(event_id)
            if attempts >= MAX_PROCESSING_ATTEMPTS and status != "received":
                conn.execute(
                    """UPDATE ingest_events SET status = 'failed', processed_at = now(),
                       errors = errors || %s WHERE id = %s AND status = %s AND attempts = %s""",
                    (
                        Jsonb(
                            [{"code": "attempts_exhausted", "message": "Recovery limit reached"}]
                        ),
                        event_id,
                        status,
                        attempts,
                    ),
                )
            else:
                try:
                    sqs.send_message(QueueUrl=queue_url, MessageBody=message_body(event_id))
                except (BotoCoreError, ClientError) as exc:
                    log.warning(
                        "sweeper publish failed; will retry in a later pass",
                        extra={
                            "fields": {
                                "ingest_event_id": str(event_id),
                                "error": type(exc).__name__,
                            }
                        },
                    )
                    continue
                conn.execute(
                    """UPDATE ingest_events SET status = 'queued', enqueued_at = now()
                       WHERE id = %s AND status = %s AND attempts = %s""",
                    (event_id, status, attempts),
                )
    return len(seen)
