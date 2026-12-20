"""Phase 8A: forced interleavings of T3/T4/T5 and the sweeper on Postgres and ElasticMQ.

Each test holds one transaction open just before COMMIT, proves through `pg_blocking_pids`
that the competing session is waiting on it (or proves that it is not), then releases it.
The outcome is checked in the database tables, not through HTTP.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from app.db import processing, repo
from app.transform import loads, transform
from app.worker.sweeper import sweep
from tests.integration.concurrency_helpers import (
    DEADLINE_SECONDS,
    LOCKED_SESSION,
    conflicts,
    event_rows,
    insert,
    key_for,
    reading,
    sensor_readings,
    wait_until_blocked,
)


def run_t4(conn, event) -> bool:
    """T4 on `conn` without committing (psycopg opened a transaction for it)."""
    return processing.complete(conn, event, transform(event.payload))


def run_t4_and_commit(conn, event) -> bool:
    done = run_t4(conn, event)
    conn.commit()
    return done


@pytest.fixture
def background():
    with ThreadPoolExecutor(max_workers=2) as threads:
        yield threads


# --- competing events for one reading key -------------------------------------


@pytest.mark.parametrize("kind", ["duplicate", "conflict"])
@pytest.mark.parametrize("held", ["earlier", "later"])
def test_competing_events_serialize_on_the_reading_and_keep_the_earliest(
    db, migrated_url, background, kind, held
):
    """Two workers complete events for the same device and timestamp at the same time.

    Whichever holds the reading row lock first, the other waits for its COMMIT and then
    reconciles against it, so the earliest-received event always ends up stored."""
    key = key_for(db)
    later_celsius = 10 if kind == "duplicate" else 15
    earlier = insert(db, key, reading(10))
    later = insert(db, key, reading(later_celsius))
    claimed = {earlier.id: repo.claim(db, earlier.id), later.id: repo.claim(db, later.id)}
    holder_id, waiter_id = (earlier.id, later.id) if held == "earlier" else (later.id, earlier.id)

    with (
        psycopg.connect(migrated_url, **LOCKED_SESSION) as holder,
        psycopg.connect(migrated_url, **LOCKED_SESSION) as waiter,
    ):
        assert run_t4(holder, claimed[holder_id])
        waiting = background.submit(run_t4_and_commit, waiter, claimed[waiter_id])
        wait_until_blocked(db, waiter.info.backend_pid, holder.info.backend_pid)
        assert not waiting.done()
        holder.commit()
        assert waiting.result(timeout=DEADLINE_SECONDS)

    later_status = (
        ("conflict", 1, "conflict", "duplicate")
        if kind == "conflict"
        else ("duplicate", 1, "duplicate", "duplicate")
    )
    assert event_rows(db, [earlier.id, later.id]) == [
        ("processed", 1, "stored", "stored"),
        later_status,
    ]
    assert sensor_readings(db) == [(478, earlier.id, Decimal("10"))]
    assert db.execute("SELECT source_ingest_event_id FROM location_readings").fetchall() == [
        (earlier.id,)
    ]
    assert conflicts(db) == ([("sensor", 478, earlier.id, later.id)] if kind == "conflict" else [])


def test_a_rolled_back_winner_releases_the_loser_and_wins_on_redelivery(
    db, migrated_url, background
):
    """The earlier event's worker dies before COMMIT while the later one waits on it."""
    key = key_for(db)
    earlier = insert(db, key, reading(10))
    later = insert(db, key, reading(15))
    first_try = repo.claim(db, earlier.id)
    later_claim = repo.claim(db, later.id)

    with (
        psycopg.connect(migrated_url, **LOCKED_SESSION) as holder,
        psycopg.connect(migrated_url, **LOCKED_SESSION) as waiter,
    ):
        assert run_t4(holder, first_try)
        waiting = background.submit(run_t4_and_commit, waiter, later_claim)
        wait_until_blocked(db, waiter.info.backend_pid, holder.info.backend_pid)
        holder.rollback()  # the crash: nothing of the earlier event's T4 survives
        assert waiting.result(timeout=DEADLINE_SECONDS)

    assert event_rows(db, [earlier.id, later.id]) == [
        ("processing", 1, None, None),
        ("processed", 1, "stored", "stored"),
    ]
    assert sensor_readings(db) == [(478, later.id, Decimal("15"))]
    assert conflicts(db) == []

    # SQS redelivers the earlier event's message; it takes the reading back.
    redelivered = repo.claim(db, earlier.id)
    assert redelivered.attempts == 2
    with psycopg.connect(migrated_url, **LOCKED_SESSION) as conn:
        assert run_t4_and_commit(conn, redelivered)

    assert event_rows(db, [earlier.id, later.id]) == [
        ("processed", 2, "stored", "stored"),
        ("conflict", 1, "conflict", "duplicate"),
    ]
    assert sensor_readings(db) == [(478, earlier.id, Decimal("10"))]
    assert conflicts(db) == [("sensor", 478, earlier.id, later.id)]


# --- fencing -------------------------------------------------------------------


def test_stale_attempts_are_refused_while_a_newer_attempt_is_committing(
    db, migrated_url, background
):
    """Attempt 1 is a slow worker whose message was redelivered as attempt 2.

    While attempt 2 is inside T4, attempt 1's completion and failure are refused at once
    (the fencing token no longer matches), and a third delivery's claim waits for
    attempt 2 to commit, then finds the event finished."""
    key = key_for(db)
    event = insert(db, key, reading(10))
    stale = repo.claim(db, event.id)
    current = repo.claim(db, event.id)
    assert (stale.attempts, current.attempts) == (1, 2)

    with (
        psycopg.connect(migrated_url, **LOCKED_SESSION) as holder,
        psycopg.connect(migrated_url, **LOCKED_SESSION) as stale_conn,
        psycopg.connect(migrated_url, autocommit=True, **LOCKED_SESSION) as third,
    ):
        assert run_t4(holder, current)
        assert not run_t4_and_commit(stale_conn, stale)
        assert not repo.mark_failed(stale_conn, event.id, {"code": "stale"}, attempt=1)
        stale_conn.commit()
        third_claim = background.submit(repo.claim, third, event.id)
        wait_until_blocked(db, third.info.backend_pid, holder.info.backend_pid)
        holder.commit()
        assert third_claim.result(timeout=DEADLINE_SECONDS) is None

    assert event_rows(db, [event.id]) == [("processed", 2, "stored", "stored")]
    assert db.execute("SELECT errors FROM ingest_events").fetchone() == ([],)
    assert sensor_readings(db) == [(478, event.id, Decimal("10"))]


# --- sweepers ------------------------------------------------------------------


class PausingSqs:
    """Pass sends through to ElasticMQ, but stop inside the first one until released."""

    def __init__(self, sqs):
        self.sqs = sqs
        self.inside = Event()
        self.release = Event()

    def send_message(self, **kwargs):
        if not self.inside.is_set():
            self.inside.set()
            assert self.release.wait(DEADLINE_SECONDS), "never released"
        return self.sqs.send_message(**kwargs)


def drain(sqs, url) -> list[str]:
    bodies = []
    while messages := sqs.receive_message(
        QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=30, WaitTimeSeconds=1
    ).get("Messages", []):
        bodies += [loads(m["Body"])["ingest_event_id"] for m in messages]
    return bodies


@pytest.fixture
def pools(migrated_url):
    with (
        ConnectionPool(
            migrated_url, min_size=1, max_size=2, open=True, kwargs=LOCKED_SESSION
        ) as first,
        ConnectionPool(
            migrated_url, min_size=1, max_size=2, open=True, kwargs=LOCKED_SESSION
        ) as second,
    ):
        yield first, second


def test_two_sweepers_never_enqueue_the_same_event_twice(db, pools, sqs, test_queues, background):
    """Two worker processes sweep at once. The first is stopped mid-send holding one
    event's row lock; the second skips that event, takes the rest, and nothing is sent
    twice."""
    key = key_for(db)
    ids = [insert(db, key, reading(10 + n)).id for n in range(3)]
    db.execute("UPDATE ingest_events SET received_at = now() - interval '3 minutes'")
    url = test_queues["queue"]
    paused = PausingSqs(sqs)

    first = background.submit(sweep, pools[0], paused, url)
    assert paused.inside.wait(DEADLINE_SECONDS)
    assert sweep(pools[1], sqs, url) == 2  # the locked event is skipped, not waited on
    paused.release.set()
    assert first.result(timeout=DEADLINE_SECONDS) == 1

    assert sorted(drain(sqs, url)) == sorted(map(str, ids))
    assert {row[0] for row in event_rows(db, ids)} == {"queued"}


def test_the_sweeper_skips_an_event_a_live_worker_is_completing(
    db, migrated_url, pools, sqs, test_queues
):
    """A slow but alive worker looks stranded (processing for 16 minutes). Its T4 holds
    the event row, so the sweeper skips it instead of re-enqueueing it."""
    key = key_for(db)
    event = insert(db, key, reading(10))
    claimed = repo.claim(db, event.id)
    db.execute("UPDATE ingest_events SET processing_started_at = now() - interval '16 minutes'")
    url = test_queues["queue"]

    with psycopg.connect(migrated_url, **LOCKED_SESSION) as holder:
        assert run_t4(holder, claimed)
        assert sweep(pools[0], sqs, url) == 0
        holder.commit()

    assert sweep(pools[0], sqs, url) == 0
    assert drain(sqs, url) == []
    assert event_rows(db, [event.id]) == [("processed", 1, "stored", "stored")]


def test_a_claim_waits_for_the_sweeper_and_then_counts_its_attempt(
    db, migrated_url, sqs, test_queues, background
):
    """The sweeper is re-enqueueing a stranded event when its new message is delivered.
    The claim waits for the sweeper's COMMIT, then takes the event as attempt 2."""
    key = key_for(db)
    event = insert(db, key, reading(10))
    repo.claim(db, event.id)
    db.execute("UPDATE ingest_events SET processing_started_at = now() - interval '16 minutes'")
    url = test_queues["queue"]
    paused = PausingSqs(sqs)

    # A one-connection pool, so the sweep runs on the backend whose pid is read here.
    with ConnectionPool(
        migrated_url, min_size=1, max_size=1, open=True, kwargs=LOCKED_SESSION
    ) as single:
        with single.connection() as conn:
            sweeper_pid = conn.info.backend_pid
        sweeping = background.submit(sweep, single, paused, url)
        assert paused.inside.wait(DEADLINE_SECONDS)
        with psycopg.connect(migrated_url, autocommit=True, **LOCKED_SESSION) as worker:
            claiming = background.submit(repo.claim, worker, event.id)
            wait_until_blocked(db, worker.info.backend_pid, sweeper_pid)
            paused.release.set()
            assert sweeping.result(timeout=DEADLINE_SECONDS) == 1
            assert claiming.result(timeout=DEADLINE_SECONDS).attempts == 2

    assert event_rows(db, [event.id]) == [("processing", 2, None, None)]
    assert drain(sqs, url) == [str(event.id)]
