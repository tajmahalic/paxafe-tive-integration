"""SQS client construction.

The webhook and worker will build a small enqueue/receive/ack wrapper on top of this
(Phases 3-4). Locally, `aws_endpoint_url` points boto3 at ElasticMQ.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3

if TYPE_CHECKING:
    from botocore.client import BaseClient

    from app.config import Settings


def make_sqs_client(settings: Settings) -> BaseClient:
    credentials: dict[str, str] = {}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        credentials = {
            "aws_access_key_id": settings.aws_access_key_id.get_secret_value(),
            "aws_secret_access_key": settings.aws_secret_access_key.get_secret_value(),
        }
    return boto3.client(
        "sqs",
        region_name=settings.aws_region,
        endpoint_url=settings.aws_endpoint_url,
        **credentials,
    )
