"""SQS consumer and sweeper. Run with uv run python -m app.worker.main."""

import logging
import signal
from threading import Event, Thread
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from psycopg_pool import ConnectionPool

from app.config import get_settings
from app.db import processing, repo
from app.logs import configure_logging
from app.messaging.sqs import make_sqs_client
from app.transform import loads, transform
from app.worker.sweeper import sweep

log = logging.getLogger(__name__)
RECEIVE_WAIT_SECONDS = 20


def handle_message(pool, sqs, queue_url, message, max_receives):
    """Leave failed or superseded work unacknowledged for SQS or the sweeper."""
    try:
        event_id = UUID(loads(message["Body"])["ingest_event_id"])
    except (KeyError, ValueError, TypeError, AttributeError):
        log.warning("invalid queue message; leaving it for redrive")
        return

    with pool.connection() as conn:
        event = repo.claim(conn, event_id)
    if event is not None:
        try:
            result = transform(event.payload)
            with pool.connection() as conn:
                completed = processing.complete(conn, event, result)
        except Exception:
            log.exception(
                "ingestion attempt failed", extra={"fields": {"ingest_event_id": str(event_id)}}
            )
            if int(message["Attributes"]["ApproximateReceiveCount"]) >= max_receives:
                with pool.connection() as conn:
                    repo.mark_failed(
                        conn,
                        event_id,
                        {"code": "processing_failed", "message": "Processing retry limit reached"},
                        attempt=event.attempts,
                    )
            return
        if not completed:
            return

    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])


def main():
    settings = get_settings()
    configure_logging(settings.log_level)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    sqs = make_sqs_client(settings, total_attempts=1, receive_wait_seconds=RECEIVE_WAIT_SECONDS)
    sweep_client = make_sqs_client(settings, total_attempts=1)
    queue_url = settings.sqs_queue_url
    with ConnectionPool(
        settings.database_url,
        min_size=1,
        max_size=4,
        timeout=settings.db_timeout_seconds,
        open=True,
    ) as pool:

        def recover():
            while not stop.is_set():
                try:
                    sweep(pool, sweep_client, queue_url)
                except Exception:
                    log.exception("sweeper pass failed")
                stop.wait(60)

        sweeper = Thread(target=recover, name="ingestion-sweeper")
        sweeper.start()
        try:
            while not stop.is_set():
                try:
                    response = sqs.receive_message(
                        QueueUrl=queue_url,
                        MaxNumberOfMessages=1,
                        WaitTimeSeconds=RECEIVE_WAIT_SECONDS,
                        MessageSystemAttributeNames=["ApproximateReceiveCount"],
                    )
                except (BotoCoreError, ClientError):
                    log.exception("SQS receive failed")
                    stop.wait(2)
                    continue
                for message in response.get("Messages", []):
                    if stop.is_set():
                        break
                    try:
                        handle_message(pool, sqs, queue_url, message, settings.sqs_max_receives)
                    except Exception:
                        log.exception("queue delivery failed; leaving it unacknowledged")
        finally:
            stop.set()
            sweeper.join()


if __name__ == "__main__":
    main()
