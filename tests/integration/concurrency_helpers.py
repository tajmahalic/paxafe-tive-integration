"""Deterministic interleaving helpers: hold a transaction open and prove another one waits.

Nothing here sleeps for a fixed time. A test holds a lock on purpose, then asks Postgres
(`pg_blocking_pids`) whether the other session is waiting on exactly that holder. The
deadlines below only bound a failure; a passing run never reaches them.
"""

from __future__ import annotations

import hashlib
from time import monotonic, sleep
from typing import Any

from app.db import repo
from app.db.jsonb import exact_dumps
from app.transform import loads
from tests.conftest import FIXTURES

SAMPLE = loads((FIXTURES / "sample-tive-payloads.json").read_bytes())["payloads"][0]["payload"]
DEADLINE_SECONDS = 15
# Test-owned sessions give up on a lock after this, so a broken lock turns into a failure
# instead of a hung test. It is longer than any wait a passing run makes.
LOCKED_SESSION = {"options": f"-c lock_timeout={DEADLINE_SECONDS}s"}


def reading(celsius: Any = 10, *, account: int = 478) -> dict:
    """Sample 1 with a chosen temperature: same device and timestamp, so the same reading key."""
    return {**SAMPLE, "AccountId": account, "Temperature": {"Celsius": celsius}}


def key_for(db, account: int = 478) -> repo.ApiKey:
    repo.ensure_account(db, account, f"Account {account}")
    return repo.create_api_key(db, account, "concurrency")[1]


def insert(db, key: repo.ApiKey, payload: dict) -> repo.NewEvent:
    digest = hashlib.sha256(
        exact_dumps(payload, sort_keys=True).encode()
    ).digest()  # as the webhook
    return repo.insert_event(db, key, payload, digest)


def wait_until(predicate, what: str) -> None:
    """Poll a condition (not a clock) until it holds; fail after the deadline."""
    deadline = monotonic() + DEADLINE_SECONDS
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.01)
    raise AssertionError(f"timed out waiting for: {what}")


def blocked_by(db, waiter_pid: int) -> list[int]:
    return db.execute("SELECT pg_blocking_pids(%s)", (waiter_pid,)).fetchone()[0]


def wait_until_blocked(db, waiter_pid: int, holder_pid: int) -> None:
    """Return once Postgres reports `waiter_pid` waiting on a lock held by `holder_pid`."""
    wait_until(
        lambda: holder_pid in blocked_by(db, waiter_pid),
        f"backend {waiter_pid} to wait on backend {holder_pid}",
    )


def backend_gone(db, pid: int) -> bool:
    return db.execute(
        "SELECT NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = %s)", (pid,)
    ).fetchone()[0]


def event_rows(db, ids) -> list[tuple]:
    """(status, attempts, sensor_outcome, location_outcome) per event, in the order given."""
    rows = dict(
        (row[0], row[1:])
        for row in db.execute(
            """SELECT id, status, attempts, sensor_outcome, location_outcome
               FROM ingest_events WHERE id = ANY(%s)""",
            (list(ids),),
        ).fetchall()
    )
    return [rows[event_id] for event_id in ids]


def sensor_readings(db) -> list[tuple]:
    return db.execute(
        """SELECT account_id, source_ingest_event_id, temperature
           FROM sensor_readings ORDER BY account_id"""
    ).fetchall()


def conflicts(db) -> list[tuple]:
    return db.execute(
        """SELECT part, account_id, kept_ingest_event_id, losing_ingest_event_id
           FROM reading_conflicts ORDER BY part"""
    ).fetchall()
