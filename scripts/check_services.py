"""Wait for local services and confirm they are usable, not merely running.

Checks Postgres (dev and test databases) and the SQS queues named in settings.
Exits non-zero with a specific message if anything is missing. Used by `make up`.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg

from app.config import ConfigError, load_settings
from app.messaging.sqs import make_sqs_client

TIMEOUT_SECONDS = 60
TEST_QUEUES = ("tive-ingest-test", "tive-ingest-test-dlq")


def _retry(label: str, check) -> None:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while True:
        try:
            detail = check()
            print(f"  ok  {label}: {detail}")
            return
        except Exception as exc:
            if time.monotonic() > deadline:
                print(f"  FAIL {label}: {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
            time.sleep(1)


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc

    def postgres(dbname: str | None = None):
        def check() -> str:
            kwargs = {"dbname": dbname} if dbname else {}
            with psycopg.connect(settings.database_url, connect_timeout=3, **kwargs) as conn:
                return conn.execute("SHOW server_version").fetchone()[0]

        return check

    sqs = make_sqs_client(settings)

    def queue(url: str):
        def check() -> str:
            attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]
            return f"visibility={attrs.get('VisibilityTimeout')}s"

        return check

    def test_queue(name: str):
        def check() -> str:
            return sqs.get_queue_url(QueueName=name)["QueueUrl"]

        return check

    print("Checking local services")
    _retry("postgres (dev db)", postgres())
    _retry("postgres (paxafe_test db)", postgres("paxafe_test"))
    _retry("sqs main queue", queue(settings.sqs_queue_url))
    if settings.sqs_dlq_url:
        _retry("sqs dead-letter queue", queue(settings.sqs_dlq_url))
    for name in TEST_QUEUES:
        _retry(f"sqs {name}", test_queue(name))
    print("All services ready")


if __name__ == "__main__":
    main()
