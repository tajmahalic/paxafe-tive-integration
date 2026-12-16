"""The local SQS emulator has the queues, redrive policy and behaviour the design relies on."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from tests.integration.safety import TEST_DLQ

EXPECTED_VISIBILITY_SECONDS = 60
SHORT_VISIBILITY = 1  # seconds; lets tests observe redelivery without waiting 60 s
ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def _attrs(sqs, url):
    return sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["All"])["Attributes"]


def _example_max_receives() -> int:
    for line in ENV_EXAMPLE.read_text().splitlines():
        if line.startswith("SQS_MAX_RECEIVES="):
            return int(line.split("=", 1)[1])
    raise AssertionError(".env.example does not set SQS_MAX_RECEIVES")


def _receive(sqs, url, *, wait=2, visibility=SHORT_VISIBILITY):
    return sqs.receive_message(
        QueueUrl=url,
        MaxNumberOfMessages=1,
        WaitTimeSeconds=wait,
        VisibilityTimeout=visibility,
        AttributeNames=["ApproximateReceiveCount"],
    ).get("Messages", [])


@pytest.mark.parametrize(
    ("queue", "dlq"),
    [("tive-ingest", "tive-ingest-dlq"), ("tive-ingest-test", "tive-ingest-test-dlq")],
)
def test_queue_settings_match_design(sqs, settings, queue, dlq):
    """Development and test queues both have the production settings (read-only check)."""
    attrs = _attrs(sqs, sqs.get_queue_url(QueueName=queue)["QueueUrl"])
    assert _attrs(sqs, sqs.get_queue_url(QueueName=dlq)["QueueUrl"])
    assert int(attrs["VisibilityTimeout"]) == EXPECTED_VISIBILITY_SECONDS
    redrive = json.loads(attrs["RedrivePolicy"])
    assert redrive["deadLetterTargetArn"].endswith(f":{dlq}")
    # The worker marks an event `failed` on the last receive, so these must agree.
    assert int(redrive["maxReceiveCount"]) == settings.sqs_max_receives
    assert int(redrive["maxReceiveCount"]) == _example_max_receives()


def test_undeleted_message_reappears_after_visibility_timeout(sqs, test_queues):
    """Control for the deletion test: without DeleteMessage the same message comes back."""
    url = test_queues["queue"]
    sqs.send_message(QueueUrl=url, MessageBody='{"ingest_event_id": "control"}')

    first = _receive(sqs, url)
    assert len(first) == 1
    assert _receive(sqs, url, wait=0) == [], "message must be hidden while in flight"

    time.sleep(SHORT_VISIBILITY + 0.5)
    again = _receive(sqs, url)
    assert len(again) == 1
    assert again[0]["MessageId"] == first[0]["MessageId"]
    assert again[0]["Attributes"]["ApproximateReceiveCount"] == "2"


def test_deleted_message_does_not_reappear(sqs, test_queues):
    """Same timing as the control, plus DeleteMessage: nothing comes back."""
    url = test_queues["queue"]
    body = json.dumps({"ingest_event_id": "00000000-0000-0000-0000-000000000001"})
    sqs.send_message(QueueUrl=url, MessageBody=body)

    first = _receive(sqs, url)
    assert len(first) == 1
    assert json.loads(first[0]["Body"]) == json.loads(body)
    sqs.delete_message(QueueUrl=url, ReceiptHandle=first[0]["ReceiptHandle"])

    time.sleep(SHORT_VISIBILITY + 0.5)
    assert _receive(sqs, url, wait=2) == []
    attrs = _attrs(sqs, url)
    assert attrs["ApproximateNumberOfMessages"] == "0"
    assert attrs["ApproximateNumberOfMessagesNotVisible"] == "0"


def test_message_moves_to_dlq_after_max_receives(sqs, settings, test_queues):
    """An unacknowledged message is redelivered with an increasing receive count and lands
    in the DLQ once it exceeds maxReceiveCount. Visibility 0 avoids waiting between receives."""
    url, dlq = test_queues["queue"], test_queues["dlq"]
    sqs.send_message(QueueUrl=url, MessageBody='{"ingest_event_id": "poison"}')

    counts = []
    for _ in range(settings.sqs_max_receives):
        msgs = _receive(sqs, url, visibility=0)
        assert len(msgs) == 1
        counts.append(int(msgs[0]["Attributes"]["ApproximateReceiveCount"]))
    assert counts == list(range(1, settings.sqs_max_receives + 1))

    # The next receive attempt moves it to the DLQ instead of delivering it.
    assert _receive(sqs, url, wait=1, visibility=0) == []

    dead = _receive(sqs, dlq)
    assert len(dead) == 1
    assert json.loads(dead[0]["Body"]) == {"ingest_event_id": "poison"}
    assert dlq.endswith(TEST_DLQ)
