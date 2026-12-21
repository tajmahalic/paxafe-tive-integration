"""Phase 8A: two independent worker processes against Postgres and ElasticMQ.

Both processes run the real worker loop through `worker_harness`, which pauses each one
inside T4 until the test tells it to commit. The test sends messages one at a time, so a
paused process cannot receive the next one: the other process must. Blocking is read
from Postgres, and every outcome is checked in the tables.
"""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
from decimal import Decimal
from threading import Thread
from uuid import UUID

import pytest

from app.messaging.sqs import message_body
from tests.integration.concurrency_helpers import (
    DEADLINE_SECONDS,
    backend_gone,
    blocked_by,
    conflicts,
    event_rows,
    insert,
    key_for,
    reading,
    sensor_readings,
    wait_until,
    wait_until_blocked,
)


class Worker:
    """One harness process. Its protocol lines arrive on a queue shared by all workers."""

    def __init__(self, name, env, lines, log_dir):
        self.name = name
        self.log = log_dir / f"{name}.log"
        with self.log.open("wb") as stderr:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "tests.integration.worker_harness"],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
            )
        Thread(target=self._read, args=(lines,), daemon=True).start()

    def _read(self, lines):
        for line in self.process.stdout:
            lines.put((self, line.split()))

    def send(self, line: str) -> None:
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def stop(self) -> None:
        """Stop cleanly, so no receive request is left open in ElasticMQ (see the harness)."""
        if self.process.poll() is None:
            self.process.stdin.close()  # a paused T4 rolls back
            self.process.terminate()
            try:
                self.process.wait(timeout=DEADLINE_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=DEADLINE_SECONDS)
        # -SIGTERM: stopped before main() installed its handler (a test that failed early).
        expected = (0, -signal.SIGTERM, -signal.SIGKILL)
        assert self.process.returncode in expected, self.log.read_text()


@pytest.fixture
def workers(migrated_url, settings, test_queues, tmp_path):
    """Start harness workers on the test database and test queue; returns (start, next_line)."""
    env = {
        **os.environ,
        "DATABASE_URL": migrated_url,
        "SQS_QUEUE_URL": test_queues["queue"],
        "SQS_DLQ_URL": test_queues["dlq"],
        "AWS_ENDPOINT_URL": settings.aws_endpoint_url,
        "AWS_REGION": settings.aws_region,
        "AWS_ACCESS_KEY_ID": settings.aws_access_key_id.get_secret_value(),
        "AWS_SECRET_ACCESS_KEY": settings.aws_secret_access_key.get_secret_value(),
    }
    lines: queue.Queue = queue.Queue()
    started: list[Worker] = []

    def start(name):
        started.append(Worker(name, env, lines, tmp_path))
        return started[-1]

    def next_line(expected: str):
        """The next protocol line from any worker, which must start with `expected`."""
        try:
            worker, fields = lines.get(timeout=DEADLINE_SECONDS)
        except queue.Empty:
            logs = "\n".join(f"{w.name}:\n{w.log.read_text()}" for w in started)
            raise AssertionError(f"no '{expected}' line from any worker\n{logs}") from None
        assert fields[0] == expected, (worker.name, fields)
        return worker, fields

    try:
        yield start, next_line
    finally:
        stop_all(started)


def stop_all(workers: list[Worker]) -> None:
    """Stop every worker, even if stopping one fails, then report the first failure. A worker
    left running keeps long-polling the test queue and would break later tests."""
    errors = []
    for worker in workers:
        try:
            worker.stop()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[0]


def send(sqs, test_queues, event_id):
    sqs.send_message(QueueUrl=test_queues["queue"], MessageBody=message_body(event_id))


def queue_empty(sqs, test_queues) -> bool:
    attrs = sqs.get_queue_attributes(
        QueueUrl=test_queues["queue"],
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return all(value == "0" for value in attrs.values())


@pytest.mark.parametrize("kind", ["duplicate", "conflict"])
def test_two_processes_complete_competing_events_out_of_order(db, sqs, test_queues, workers, kind):
    """The later event reaches a worker first and holds the reading; the earlier event goes
    to the other process, which waits on it, then takes the reading over."""
    start, next_line = workers
    start("worker-a"), start("worker-b")
    key = key_for(db)
    earlier = insert(db, key, reading(10))
    later = insert(db, key, reading(10 if kind == "duplicate" else 15))

    send(sqs, test_queues, later.id)
    holder, (_, event_id, attempts, holder_pid, _) = next_line("start")
    assert (UUID(event_id), attempts) == (later.id, "1")
    assert next_line("ready")[1][1:] == [str(later.id), "1"]

    send(sqs, test_queues, earlier.id)
    waiter, (_, event_id, _, waiter_pid, _) = next_line("start")
    assert waiter is not holder and UUID(event_id) == earlier.id
    wait_until_blocked(db, int(waiter_pid), int(holder_pid))

    holder.send("commit")
    assert next_line("ready") == (waiter, ["ready", str(earlier.id), "1"])
    waiter.send("commit")
    wait_until(lambda: queue_empty(sqs, test_queues), "both messages acknowledged")

    assert event_rows(db, [earlier.id, later.id]) == [
        ("processed", 1, "stored", "stored"),
        ("conflict", 1, "conflict", "duplicate")
        if kind == "conflict"
        else ("duplicate", 1, "duplicate", "duplicate"),
    ]
    assert sensor_readings(db) == [(478, earlier.id, Decimal("10"))]
    assert conflicts(db) == ([("sensor", 478, earlier.id, later.id)] if kind == "conflict" else [])


def test_a_worker_killed_before_commit_is_taken_over_by_the_other_process(
    db, sqs, test_queues, workers
):
    """SIGKILL between T4 and COMMIT. Postgres rolls the attempt back, the message comes
    back when its visibility ends (forced to now here), and the other process finishes it."""
    start, next_line = workers
    start("worker-a"), start("worker-b")
    key = key_for(db)
    event = insert(db, key, reading(10))

    send(sqs, test_queues, event.id)
    victim, (_, _, attempts, victim_pid, receipt) = next_line("start")
    assert attempts == "1"
    next_line("ready")
    victim.process.send_signal(signal.SIGKILL)
    victim.process.wait(timeout=DEADLINE_SECONDS)
    wait_until(lambda: backend_gone(db, int(victim_pid)), "the killed worker's backend to end")

    assert event_rows(db, [event.id]) == [("processing", 1, None, None)]
    assert sensor_readings(db) == []

    # The visibility timeout (60 s) ends: SQS makes the message visible again.
    sqs.change_message_visibility(
        QueueUrl=test_queues["queue"], ReceiptHandle=receipt, VisibilityTimeout=0
    )
    survivor, (_, event_id, attempts, _, _) = next_line("start")
    assert survivor is not victim and (UUID(event_id), attempts) == (event.id, "2")
    next_line("ready")
    survivor.send("commit")
    wait_until(lambda: queue_empty(sqs, test_queues), "the message acknowledged")

    assert event_rows(db, [event.id]) == [("processed", 2, "stored", "stored")]
    assert sensor_readings(db) == [(478, event.id, Decimal("10"))]
    assert sqs.receive_message(QueueUrl=test_queues["dlq"]).get("Messages", []) == []


def test_two_accounts_with_the_same_device_and_time_never_touch_each_other(
    db, sqs, test_queues, workers
):
    """Account 478's event is held mid-T4. Account 999's event for the same IMEI and
    timestamp finishes T4 on the other process without waiting, and neither is a conflict.
    A later 478 event, reconciled once both are committed, still sees only account 478."""
    start, next_line = workers
    start("worker-a"), start("worker-b")
    event_478 = insert(db, key_for(db, 478), reading(10, account=478))
    event_999 = insert(db, key_for(db, 999), reading(15, account=999))

    send(sqs, test_queues, event_478.id)
    holder, (_, event_id, _, holder_pid, _) = next_line("start")
    assert UUID(event_id) == event_478.id
    next_line("ready")

    send(sqs, test_queues, event_999.id)
    other, (_, event_id, _, other_pid, _) = next_line("start")
    assert other is not holder and UUID(event_id) == event_999.id
    assert next_line("ready") == (other, ["ready", str(event_999.id), "1"])
    assert int(holder_pid) not in blocked_by(db, int(other_pid))

    other.send("commit")
    holder.send("commit")
    wait_until(lambda: queue_empty(sqs, test_queues), "both messages acknowledged")

    assert event_rows(db, [event_478.id, event_999.id]) == [
        ("processed", 1, "stored", "stored"),
        ("processed", 1, "stored", "stored"),
    ]
    assert sensor_readings(db) == [
        (478, event_478.id, Decimal("10")),
        (999, event_999.id, Decimal("15")),
    ]
    assert db.execute(
        "SELECT account_id, source_ingest_event_id FROM location_readings ORDER BY account_id"
    ).fetchall() == [(478, event_478.id), (999, event_999.id)]
    assert conflicts(db) == []

    later_478 = insert(db, key_for(db, 478), reading(20, account=478))
    send(sqs, test_queues, later_478.id)
    worker, _ = next_line("start")
    assert next_line("ready")[1] == ["ready", str(later_478.id), "1"]
    worker.send("commit")
    wait_until(lambda: queue_empty(sqs, test_queues), "the third message acknowledged")

    assert event_rows(db, [event_478.id, event_999.id, later_478.id]) == [
        ("processed", 1, "stored", "stored"),
        ("processed", 1, "stored", "stored"),
        ("conflict", 1, "conflict", "duplicate"),
    ]
    assert conflicts(db) == [("sensor", 478, event_478.id, later_478.id)]
