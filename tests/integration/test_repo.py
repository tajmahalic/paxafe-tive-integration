"""Keys, and status transitions that change nothing when the row has already moved on."""

from __future__ import annotations

import hashlib
import threading
from decimal import Decimal as D

import psycopg
import pytest
from psycopg.errors import CheckViolation

from app.db import repo
from scripts.create_api_key import main as create_key_main
from tests.integration.db_helpers import account_key_event

SHA = hashlib.sha256(b"{}").digest()

# --- keys --------------------------------------------------------------------


def test_a_key_is_found_by_its_value_and_only_its_hash_is_stored(db):
    repo.ensure_account(db, 478, "Account 478")
    key, record = repo.create_api_key(db, 478, "reviewer")
    assert key.startswith("pxk_") and len(key) == 4 + 43
    assert repo.find_active_key(db, key) == record
    assert record.key_prefix == key[:12]
    stored = db.execute("SELECT key_hash, key_prefix FROM api_keys").fetchone()
    assert stored == (hashlib.sha256(key.encode()).digest(), key[:12])
    assert key.encode() not in b"".join(str(v).encode() for v in stored)


def test_unknown_and_revoked_keys_are_not_found(db):
    repo.ensure_account(db, 478, "Account 478")
    key, record = repo.create_api_key(db, 478, "reviewer")
    assert repo.find_active_key(db, key + "x") is None
    db.execute("UPDATE api_keys SET revoked_at = now() WHERE id = %s", (record.id,))
    assert repo.find_active_key(db, key) is None


def test_two_keys_are_different(db):
    repo.ensure_account(db, 478, "Account 478")
    assert repo.create_api_key(db, 478, "a")[0] != repo.create_api_key(db, 478, "b")[0]


def test_ensure_account_keeps_an_existing_account(db):
    repo.ensure_account(db, 478, "First name")
    repo.ensure_account(db, 478, "Second name")
    assert db.execute("SELECT name FROM accounts").fetchall() == [("First name",)]


def test_the_key_script_prints_a_working_key_once(db, migrated_url, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", migrated_url)
    monkeypatch.chdir("/")  # no .env file to read: settings come from the environment only
    monkeypatch.setenv("SQS_QUEUE_URL", "http://localhost:9324/000000000000/tive-ingest-test")
    assert create_key_main(["--account", "999", "--name", "reviewer"]) == 0
    key = capsys.readouterr().out.strip().splitlines()[-1]
    found = repo.find_active_key(db, key)
    assert found is not None and found.account_id == 999 and found.name == "reviewer"
    assert db.execute("SELECT name FROM accounts").fetchall() == [("Account 999",)]


# --- events and transitions ----------------------------------------------------


def test_insert_event_saves_the_payload_as_received(db):
    key, event = account_key_event(db)
    row = db.execute(
        "SELECT status, account_id, api_key_id, payload, attempts FROM ingest_events WHERE id = %s",
        (event.id,),
    ).fetchone()
    assert row == ("received", 478, key.id, {"DeviceId": "357937071562104"}, 0)


def test_the_normal_path(db):
    _, event = account_key_event(db)
    assert repo.mark_queued(db, event.id)
    claimed = repo.claim(db, event.id)
    assert claimed is not None
    assert (claimed.id, claimed.account_id, claimed.attempts) == (event.id, 478, 1)
    assert claimed.payload == {"DeviceId": "357937071562104"}
    assert repo.event_status(db, event.id) == "processing"


def test_a_late_enqueue_confirmation_cannot_undo_a_claim(db):
    """The worker got the SQS message before the webhook's T2 ran (ARCHITECTURE §11)."""
    _, event = account_key_event(db)
    assert repo.claim(db, event.id) is not None
    assert repo.mark_queued(db, event.id) is False
    assert repo.event_status(db, event.id) == "processing"


def test_redelivery_counts_attempts(db):
    _, event = account_key_event(db)
    repo.claim(db, event.id)
    assert repo.claim(db, event.id).attempts == 2


@pytest.mark.parametrize("final", ["processed", "partial", "duplicate", "conflict", "rejected"])
def test_a_finished_event_is_not_claimed_again(db, final):
    _, event = account_key_event(db)
    repo.claim(db, event.id)
    db.execute("UPDATE ingest_events SET status = %s WHERE id = %s", (final, event.id))
    assert repo.claim(db, event.id) is None
    assert repo.mark_failed(db, event.id, {"code": "x"}, attempt=1) is False
    assert repo.event_status(db, event.id) == final


def test_failed_then_redriven(db):
    _, event = account_key_event(db)
    repo.claim(db, event.id)
    assert repo.mark_failed(db, event.id, {"code": "unexpected", "message": "boom"}, attempt=1)
    errors = db.execute("SELECT errors FROM ingest_events WHERE id = %s", (event.id,)).fetchone()
    assert errors == ([{"code": "unexpected", "message": "boom"}],)
    assert repo.claim(db, event.id).attempts == 2  # operator redrive from the DLQ


def test_a_stale_worker_cannot_fail_a_newer_attempt(db):
    """Attempt 1's worker is slow; the message is redelivered and claimed as attempt 2.
    Attempt 1 then gives up: its mark_failed must not touch attempt 2's run."""
    _, event = account_key_event(db)
    first = repo.claim(db, event.id)
    second = repo.claim(db, event.id)
    assert (first.attempts, second.attempts) == (1, 2)
    assert repo.mark_failed(db, event.id, {"code": "stale"}, attempt=first.attempts) is False
    assert repo.event_status(db, event.id) == "processing"
    assert repo.mark_failed(db, event.id, {"code": "x"}, attempt=second.attempts) is True


def test_every_claim_restarts_the_processing_clock(db):
    """The sweeper (Phase 4) must time out 'processing' by processing_started_at: a
    re-claim leaves status_changed_at alone because the status does not change."""
    _, event = account_key_event(db)

    def clocks():
        sql = "SELECT processing_started_at, status_changed_at FROM ingest_events WHERE id = %s"
        return db.execute(sql, (event.id,)).fetchone()

    repo.claim(db, event.id)
    started_1, changed_1 = clocks()
    repo.claim(db, event.id)
    started_2, changed_2 = clocks()
    assert started_2 > started_1
    assert changed_2 == changed_1


def test_only_a_processing_event_can_fail(db):
    _, event = account_key_event(db)
    assert repo.mark_failed(db, event.id, {"code": "x"}, attempt=0) is False
    assert repo.event_status(db, event.id) == "received"


def test_unknown_event(db):
    _, event = account_key_event(db)
    other = event.id.__class__(int=event.id.int ^ 1)
    assert repo.claim(db, other) is None
    assert repo.mark_queued(db, other) is False
    assert repo.event_status(db, other) is None


# --- the database trigger is the backstop for any other status change ----------

ALL = ["received", "queued", "processing", "processed", "partial", "duplicate", "conflict",
       "rejected", "failed"]  # fmt: skip

# The edges of the state diagram in ARCHITECTURE §9, written out again here on purpose.
ALLOWED = {
    ("received", "queued"), ("received", "processing"), ("queued", "processing"),
    ("failed", "processing"), ("processing", "queued"), ("queued", "failed"),
    ("processing", "failed"), ("processing", "processed"), ("processing", "partial"),
    ("processing", "duplicate"), ("processing", "conflict"), ("processing", "rejected"),
    ("processed", "duplicate"), ("processed", "conflict"), ("duplicate", "processed"),
    ("duplicate", "conflict"), ("conflict", "processed"), ("conflict", "duplicate"),
    ("partial", "conflict"), ("conflict", "partial"),
}  # fmt: skip


def force_status(conn, event_id, status):
    """Put a row in any status by turning the trigger off for this one statement."""
    conn.execute("ALTER TABLE ingest_events DISABLE TRIGGER ingest_events_check_transition")
    try:
        conn.execute("UPDATE ingest_events SET status = %s WHERE id = %s", (status, event_id))
    finally:
        conn.execute("ALTER TABLE ingest_events ENABLE TRIGGER ingest_events_check_transition")


@pytest.mark.parametrize("old", ALL)
def test_the_trigger_allows_exactly_the_state_machine(db, old):
    _, event = account_key_event(db)
    for new in ALL:
        if new == old:
            continue
        force_status(db, event.id, old)
        change = "UPDATE ingest_events SET status = %s WHERE id = %s"
        if (old, new) in ALLOWED:
            db.execute(change, (new, event.id))
            assert repo.event_status(db, event.id) == new
        else:
            with pytest.raises(CheckViolation, match=f"{old} -> {new} is not allowed"):
                db.execute(change, (new, event.id))


def test_the_repo_transitions_are_all_allowed_by_the_trigger():
    for target, sources in [
        ("queued", repo.QUEUE_FROM),
        ("processing", repo.CLAIM_FROM),
        ("failed", repo.FAIL_FROM),
    ]:
        for source in sources:
            assert source == target or (source, target) in ALLOWED


def test_status_changed_at_moves_only_when_the_status_changes(db):
    _, event = account_key_event(db)

    def changed_at():
        sql = "SELECT status_changed_at FROM ingest_events WHERE id = %s"
        return db.execute(sql, (event.id,)).fetchone()[0]

    before = changed_at()
    db.execute("UPDATE ingest_events SET warnings = '[]' WHERE id = %s", (event.id,))
    assert changed_at() == before
    repo.mark_queued(db, event.id)
    assert changed_at() > before


# --- races -------------------------------------------------------------------


def test_two_workers_claiming_at_once_both_count_an_attempt(migrated_url, db):
    """Visibility timeout expired, so two workers hold the same message. Both claims apply
    (redelivery is allowed) and neither attempt is lost."""
    _, event = account_key_event(db)
    results = race(migrated_url, lambda conn: repo.claim(conn, event.id))
    assert all(r is not None for r in results)
    assert sorted(r.attempts for r in results) == [1, 2]


def test_a_slow_enqueue_never_undoes_a_claim(migrated_url, db):
    """The webhook's T2 and the worker's T3 race on a 'received' row. Whichever runs first,
    the claim succeeds and the row ends 'processing'. Repeated to cover both orders."""
    outcomes = set()
    for _ in range(25):
        _, event = account_key_event(db)
        queued, claimed = race(
            migrated_url,
            lambda conn, e=event: repo.mark_queued(conn, e.id),
            lambda conn, e=event: repo.claim(conn, e.id),
        )
        assert claimed is not None and claimed.attempts == 1
        assert repo.event_status(db, event.id) == "processing"
        outcomes.add(queued)
    print(
        f"enqueue won the race in some runs: {True in outcomes}; lost in some: {False in outcomes}"
    )


def race(url, *actions):
    """Run each action (or the single action twice) on its own connection, released together."""
    if len(actions) == 1:
        actions = actions * 2
    barrier = threading.Barrier(len(actions))
    results: list = [None] * len(actions)
    errors: list[BaseException] = []

    def run(i, action):
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                barrier.wait()
                results[i] = action(conn)
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i, a)) for i, a in enumerate(actions)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return results


# --- exact JSON round trip (Phase 2 review, finding 1) ------------------------


def test_a_payload_round_trips_through_jsonb_exactly(db):
    """Numbers come back as the same Decimals, with every digit and the scale kept."""
    from app.transform import loads

    text = (
        '{"DeviceId": "357937071562104", "Temperature": {"Celsius": 10.078125, '
        '"Fahrenheit": 50.50}, "Big": 12345678901234567890.123456789, "Count": 5, '
        '"Neg": -0.000001, "Flag": true, "Nothing": null, "List": [1.10, "x"]}'
    )
    payload = loads(text)
    repo.ensure_account(db, 478, "Account 478")
    _, key = repo.create_api_key(db, 478, "test")
    event = repo.insert_event(db, key, payload, SHA)
    back = repo.claim(db, event.id).payload
    assert back == payload
    assert str(back["Temperature"]["Fahrenheit"]) == "50.50"  # scale kept, not 50.5
    assert str(back["Big"]) == "12345678901234567890.123456789"  # no float digits lost
    assert type(back["Temperature"]["Celsius"]) is D and type(back["Count"]) is int
    stored = db.execute(
        "SELECT payload #>> '{Temperature,Fahrenheit}', payload ->> 'Big' FROM ingest_events"
    ).fetchone()
    assert stored == ("50.50", "12345678901234567890.123456789")  # exact inside Postgres too


def test_errors_with_decimal_values_are_stored_exactly(db):
    _, event = account_key_event(db)
    repo.claim(db, event.id)
    repo.mark_failed(db, event.id, {"code": "x", "raw": D("100.04")}, attempt=1)
    errors = db.execute("SELECT errors FROM ingest_events").fetchone()[0]
    assert errors == [{"code": "x", "raw": D("100.04")}]


def test_values_jsonb_cannot_hold_are_refused_before_writing(db):
    key, _ = account_key_event(db)
    for bad in (D("NaN"), D("Infinity"), float("nan")):
        with pytest.raises(ValueError):
            repo.insert_event(db, key, {"x": bad}, SHA)
