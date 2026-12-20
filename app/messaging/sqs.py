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


def make_sqs_client(
    settings: Settings, *, total_attempts: int = 3, long_poll: bool = False
) -> BaseClient:
    credentials: dict[str, str] = {}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        credentials = {
            "aws_access_key_id": settings.aws_access_key_id.get_secret_value(),
            "aws_secret_access_key": settings.aws_secret_access_key.get_secret_value(),
        }
    timeout = settings.sqs_timeout_seconds
    return boto3.client(
        "sqs",
        region_name=settings.aws_region,
        endpoint_url=settings.aws_endpoint_url,
        config=Config(
            connect_timeout=timeout,
            read_timeout=max(timeout, 25) if long_poll else timeout,
            retries={"total_max_attempts": total_attempts, "mode": "standard"},
        ),
        **credentials,
    )


def message_body(ingest_event_id: object) -> str:
    return json.dumps({"ingest_event_id": str(ingest_event_id)})
