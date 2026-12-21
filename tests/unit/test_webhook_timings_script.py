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
    line("2026-12-20T23:31:00.000+00:00", total=900.0, t1_exec=100.0, sqs_publish=3.0),
    json.dumps({"ts": "2026-12-20T23:30:00+00:00", "message": "request", "duration_ms": 5}),
    "not json at all",
]


def test_only_accepted_lines_are_summarised():
    count, stats = summarise(timings(LINES))
    assert count == 3
    assert stats["total"] == {"n": 3, "p50": 20.0, "p95": 900.0, "p99": 900.0, "max": 900.0}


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
    stage_rows = [r for r in out.splitlines()[2:] if not r.startswith("*")]
    assert stage_rows[-1].startswith("total")  # total comes last


def test_a_stage_missing_from_some_lines_reports_its_own_count():
    count, stats = summarise(timings(LINES))
    assert count == 3
    assert stats["sqs_publish"]["n"] == 1  # only one request finished its publish
    assert stats["t1_exec"]["n"] == 3


def test_cli_flags_stages_recorded_by_fewer_lines(monkeypatch, capsys):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(LINES)))
    main([])
    rows = {r.split()[0]: r for r in capsys.readouterr().out.splitlines()}
    assert rows["sqs_publish"].split()[1] == "1" and rows["sqs_publish"].endswith("*")
    assert not rows["t1_exec"].endswith("*")
    assert "did not finish in time" in rows["*"]
