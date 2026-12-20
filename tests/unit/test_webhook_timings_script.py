"""scripts/webhook_timings.py: summarising logged webhook stage timings."""

from __future__ import annotations

import json

from scripts.webhook_timings import main, summarise, timings


def line(ts: str, **stages: float) -> str:
    record = {"ts": ts, "message": "webhook accepted", "timings_ms": stages}
    return "api-1  | " + json.dumps(record)


LINES = [
    line("2026-12-20T23:30:00.000+00:00", total=10.0, t1_exec=2.0),
    line("2026-12-20T23:30:01.000+00:00", total=20.0, t1_exec=4.0),
    line("2026-12-20T23:31:00.000+00:00", total=900.0, t1_exec=100.0),
    json.dumps({"ts": "2026-12-20T23:30:00+00:00", "message": "request", "duration_ms": 5}),
    "not json at all",
]


def test_only_accepted_lines_are_summarised():
    count, stats = summarise(timings(LINES))
    assert count == 3
    assert stats["total"] == {"p50": 20.0, "p95": 900.0, "p99": 900.0, "max": 900.0}


def test_a_time_window_filters_lines():
    count, stats = summarise(
        timings(LINES, since="2026-12-20T23:30:00Z", until="2026-12-20T23:30:30Z")
    )
    assert count == 2
    assert stats["t1_exec"]["max"] == 4.0


def test_cli_prints_a_table(monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(LINES)))
    assert main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("3 accepted webhooks")
    assert out.strip().splitlines()[-1].startswith("total")
