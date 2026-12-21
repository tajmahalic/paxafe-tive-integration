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


def test_snapshotting_while_other_threads_add_stages_is_safe():
    """An abandoned SQS thread can add a stage while the handler snapshots. Without the
    lock, iterating a dict that another thread is growing raises RuntimeError."""
    timer = StageTimer()
    stop = threading.Event()

    def hammer(i: int) -> None:
        n = 0
        while not stop.is_set():
            timer.add(f"s{i}_{n}", 0.0001)  # a new key every time: the dict keeps growing
            n += 1

    threads = [threading.Thread(target=hammer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    try:
        deadline = time.perf_counter() + 0.5
        while time.perf_counter() < deadline:
            with timer._lock:  # reopen so later adds keep landing
                timer._closed = False
            timer.snapshot()
    finally:
        stop.set()
        for t in threads:
            t.join()


def test_a_stage_finishing_after_the_snapshot_is_dropped():
    timer = StageTimer()
    timer.add("early", 0.001)
    logged = timer.snapshot()
    timer.add("late", 0.001)  # an abandoned thread finishing after the log line
    assert "late" not in logged
    assert "late" not in timer.snapshot()
    assert timer.snapshot()["early"] == logged["early"]
