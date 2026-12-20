"""Stage timer used for webhook timing logs (app/api/timing.py)."""

from __future__ import annotations

import threading
import time

from app.api.timing import StageTimer


def test_stages_accumulate_in_milliseconds_and_total_covers_them():
    timer = StageTimer()
    with timer.stage("a"):
        time.sleep(0.02)
    with timer.stage("a"):
        time.sleep(0.01)
    timer.add("b", 0.005)
    out = timer.snapshot()
    assert 25 <= out["a"] < 200
    assert out["b"] == 5.0
    assert out["total"] >= out["a"]  # b was added by hand, not elapsed


def test_a_stage_that_raises_is_still_timed():
    timer = StageTimer()
    try:
        with timer.stage("boom"):
            raise ValueError
    except ValueError:
        pass
    assert "boom" in timer.snapshot()


def test_in_thread_records_the_wait_for_a_thread_then_runs_the_function():
    timer = StageTimer()
    run = timer.in_thread("job", lambda x, y: x + y, 2, 3)
    time.sleep(0.02)  # the thread "starts" late
    result = []
    t = threading.Thread(target=lambda: result.append(run()))
    t.start()
    t.join()
    assert result == [5]
    assert timer.snapshot()["job_thread_wait"] >= 20


def test_snapshot_holds_only_stage_names_and_numbers():
    timer = StageTimer()
    timer.add("x", 0.001)
    assert all(isinstance(k, str) and isinstance(v, float) for k, v in timer.snapshot().items())
