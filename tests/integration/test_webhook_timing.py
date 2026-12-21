"""The accepted-webhook log line carries per-stage timings, and nothing sensitive."""

from __future__ import annotations

import json
import logging
from threading import Event

from app.api import webhook
from app.api.timing import StageTimer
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


def test_an_abandoned_sqs_thread_finishing_after_the_log_line_is_dropped(
    client,  # noqa: F811
    keys,  # noqa: F811
    caplog,
    monkeypatch,
):
    """Timeout path: SQS outlasts the enqueue budget, so the handler answers `received`
    and logs its timings while the publish thread is still running. When that thread
    finishes, its stage must not reach the logged timings or break the timer."""
    timers: list[StageTimer] = []

    class Recording(StageTimer):
        def __init__(self) -> None:
            super().__init__()
            timers.append(self)

    entered, release, published = Event(), Event(), Event()
    real_publish = webhook._publish

    def slow_send(**kwargs):
        entered.set()
        release.wait(12)

    def publish_then_signal(request, event):
        try:
            return real_publish(request, event)
        finally:
            published.set()

    monkeypatch.setattr(webhook, "StageTimer", Recording)
    monkeypatch.setattr(client.app.state.sqs, "send_message", slow_send)
    monkeypatch.setattr(webhook, "_publish", publish_then_signal)
    caplog.set_level(logging.INFO)
    try:
        r = post(client, SAMPLE_1, keys["478"])
        assert r.status_code == 202 and r.json()["status"] == "received"
        assert entered.is_set()
        [line] = accepted_lines(caplog)
        logged = line["timings_ms"]
        assert "sqs_thread_wait" in logged  # the thread started...
        assert "sqs_publish" not in logged and "t2_exec" not in logged  # ...but never finished
        assert logged["total"] >= 1900  # waited out the 2 s post-commit budget
    finally:
        release.set()
    assert published.wait(5)  # the abandoned thread has now recorded sqs_publish
    [timer] = timers
    after = timer.snapshot()
    assert "sqs_publish" not in after
    assert {k: v for k, v in after.items() if k != "total"} == {
        k: v for k, v in logged.items() if k != "total"
    }
