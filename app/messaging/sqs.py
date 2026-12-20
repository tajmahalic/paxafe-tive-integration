"""SQS client construction and the webhook's enqueue.

Locally, `aws_endpoint_url` points boto3 at ElasticMQ. The message body is only the event
id (a claim check): the payload lives in Postgres.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from botocore.client import BaseClient

    from app.config import Settings


LONG_POLL_READ_MARGIN_SECONDS = 5


def make_sqs_client(
    settings: Settings, *, total_attempts: int = 3, receive_wait_seconds: int = 0
) -> BaseClient:
    credentials: dict[str, str] = {}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        credentials = {
            "aws_access_key_id": settings.aws_access_key_id.get_secret_value(),
            "aws_secret_access_key": settings.aws_secret_access_key.get_secret_value(),
        }
    timeout = settings.sqs_timeout_seconds
    read_timeout = (
        max(timeout, receive_wait_seconds + LONG_POLL_READ_MARGIN_SECONDS)
        if receive_wait_seconds
        else timeout
    )
    return boto3.client(
        "sqs",
        region_name=settings.aws_region,
        endpoint_url=settings.aws_endpoint_url,
        config=Config(
            connect_timeout=timeout,
            read_timeout=read_timeout,
            retries={"total_max_attempts": total_attempts, "mode": "standard"},
        ),
        **credentials,
    )


def message_body(ingest_event_id: object) -> str:
    return json.dumps({"ingest_event_id": str(ingest_event_id)})
