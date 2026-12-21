"""Per-request stage timings for the webhook, to find where request time goes.

Durations come from a monotonic clock (`perf_counter`) and are logged as milliseconds on
the existing "webhook accepted" line. Only stage names and numbers are recorded: never a
key, a payload or anything derived from one.

Stages that run in a worker thread also record how long they waited for a thread
(`*_thread_wait`). Database stages record how long they waited for a pooled connection
(`*_pool_wait`) separately from the work done on it (`*_exec`, including the commit).

A timer is shared between the handler and the worker threads it starts, and the SQS publish
thread may outlive the request: when the enqueue budget runs out, the handler stops waiting
(`abandon_on_cancel`) and logs its snapshot while the thread keeps running. All access is
therefore under a lock, and `snapshot()` closes the timer, so a stage that finishes after the
line is logged is dropped instead of mutating the timer underneath it. A stage absent from a
line did not finish before the response.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import perf_counter
from typing import Any, TypeVar

from fastapi import Request

T = TypeVar("T")


class StageTimer:
    def __init__(self) -> None:
        self.started = perf_counter()
        self._ms: dict[str, float] = {}
        self._lock = threading.Lock()
        self._closed = False

    def add(self, stage: str, seconds: float) -> None:
        """Add to a stage. Safe from any thread; ignored once the timer is closed."""
        with self._lock:
            if not self._closed:
                self._ms[stage] = self._ms.get(stage, 0.0) + seconds * 1000

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = perf_counter()
        try:
            yield
        finally:
            self.add(name, perf_counter() - t0)

    def in_thread(self, name: str, fn: Callable[..., T], *args: Any) -> Callable[[], T]:
        """`fn(*args)` wrapped to record, once it starts in a worker thread, how long it
        waited for one. Create it right before handing it to the thread pool."""
        queued = perf_counter()

        def run() -> T:
            self.add(f"{name}_thread_wait", perf_counter() - queued)
            return fn(*args)

        return run

    def snapshot(self) -> dict[str, float]:
        """Every stage finished so far, plus `total` since the timer was created, in ms.
        Closes the timer: later `add` calls (from abandoned threads) are ignored."""
        with self._lock:
            self._closed = True
            out = {k: round(v, 1) for k, v in self._ms.items()}
        out["total"] = round((perf_counter() - self.started) * 1000, 1)
        return out


def timer_for(request: Request) -> StageTimer | None:
    return getattr(request.state, "timings", None)


@contextmanager
def timed_connection(request: Request, name: str) -> Iterator[Any]:
    """A pooled connection, recording `{name}_pool_wait` (getting it) and `{name}_exec`
    (the work done with it, including the commit as the pool's block exits). Nothing is
    recorded if the block fails: only accepted requests log their timings."""
    timer = timer_for(request)
    t0 = perf_counter()
    with request.app.state.pool.connection() as conn:
        t1 = perf_counter()
        yield conn
    if timer is not None:
        timer.add(f"{name}_pool_wait", t1 - t0)
        timer.add(f"{name}_exec", perf_counter() - t1)
