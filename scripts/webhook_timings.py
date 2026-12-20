"""Summarise the per-stage timings that accepted webhooks log (app/api/timing.py).

Reads log text on stdin (`docker compose logs api`, or Render logs saved to a file),
keeps the JSON "webhook accepted" lines, optionally only those between two ISO times, and
prints p50/p95/p99/max per stage in milliseconds:

    docker compose logs --no-log-prefix api | uv run python scripts/webhook_timings.py
    uv run python scripts/webhook_timings.py --since 2026-12-20T23:30:00Z < render.log
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from datetime import datetime


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def timings(lines: Iterable[str], since: str | None = None, until: str | None = None):
    lo, hi = (_when(since) if since else None), (_when(until) if until else None)
    for line in lines:
        start = line.find("{")
        if start < 0 or "webhook accepted" not in line:
            continue
        try:
            record = json.loads(line[start:])
        except ValueError:
            continue
        stages = record.get("timings_ms")
        if record.get("message") != "webhook accepted" or not isinstance(stages, dict):
            continue
        ts = _when(record["ts"])
        if (lo and ts < lo) or (hi and ts > hi):
            continue
        yield stages


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def summarise(records: Iterable[dict]) -> tuple[int, dict[str, dict[str, float]]]:
    by_stage: dict[str, list[float]] = {}
    count = 0
    for stages in records:
        count += 1
        for name, ms in stages.items():
            by_stage.setdefault(name, []).append(float(ms))
    out = {
        name: {
            "p50": percentile(v, 0.50),
            "p95": percentile(v, 0.95),
            "p99": percentile(v, 0.99),
            "max": max(v),
        }
        for name, v in by_stage.items()
    }
    return count, out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", help="ISO time; ignore earlier lines")
    parser.add_argument("--until", help="ISO time; ignore later lines")
    args = parser.parse_args(argv)
    count, stats = summarise(timings(sys.stdin, args.since, args.until))
    print(f"{count} accepted webhooks")
    if count:
        print(f"{'stage':<18}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}")
        for name in sorted(stats, key=lambda n: (n == "total", n)):
            s = stats[name]
            print(f"{name:<18}{s['p50']:>9.1f}{s['p95']:>9.1f}{s['p99']:>9.1f}{s['max']:>9.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
