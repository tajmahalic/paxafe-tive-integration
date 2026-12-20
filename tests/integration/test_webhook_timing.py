"""The accepted-webhook log line carries per-stage timings, and nothing sensitive."""

from __future__ import annotations

import json
import logging

from app.logs import JsonFormatter
from tests.integration.test_api import SAMPLE_1, api_settings, client, keys, post  # noqa: F401

STAGES = {
    "auth_thread_wait",
    "auth_pool_wait",
    "auth_exec",
    "read_body",
    "parse_check_hash",
    "t1_thread_wait",
    "t1_pool_wait",
    "t1_exec",
    "sqs_thread_wait",
    "sqs_publish",
    "t2_thread_wait",
    "t2_pool_wait",
    "t2_exec",
    "total",
}


def accepted_lines(caplog):
    return [
        json.loads(JsonFormatter().format(r))
        for r in caplog.records
        if r.getMessage() == "webhook accepted"
    ]


def test_an_accepted_webhook_logs_every_stage(client, keys, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    r = post(client, SAMPLE_1, keys["478"])
    assert r.status_code == 202 and r.json()["status"] == "queued"
    [line] = accepted_lines(caplog)
    timings = line["timings_ms"]
    assert set(timings) == STAGES
    assert all(isinstance(v, float) and v >= 0 for v in timings.values())
    assert timings["total"] >= max(v for k, v in timings.items() if k != "total")


def test_the_timing_line_holds_no_key_or_payload(client, keys, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    post(client, SAMPLE_1, keys["478"])
    [line] = accepted_lines(caplog)
    text = json.dumps(line)
    assert keys["478"] not in text
    assert str(SAMPLE_1["DeviceId"]) not in text
    assert "Temperature" not in text


def test_a_rejected_request_logs_no_timings(client, keys, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    assert post(client, SAMPLE_1, "pxk_unknown_key_value").status_code == 401
    assert accepted_lines(caplog) == []
