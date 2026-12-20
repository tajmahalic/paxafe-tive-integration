"""Phase 4 worker verification on Postgres and ElasticMQ."""

from concurrent.futures import ThreadPoolExecutor
from itertools import permutations, product

import pytest
from botocore.exceptions import EndpointConnectionError
from psycopg import sql
from psycopg_pool import ConnectionPool

from app.api.status import ingestion_body
from app.db import processing, repo
from app.messaging.sqs import make_sqs_client, message_body
from app.transform import loads, transform
from app.worker import main
from app.worker.sweeper import sweep
from tests.conftest import FIXTURES

SAMPLES = [
    sample["payload"]
    for sample in loads((FIXTURES / "sample-tive-payloads.json").read_bytes())["payloads"]
]


@pytest.fixture
def worker_pool(db, migrated_url):
    with ConnectionPool(migrated_url, min_size=1, max_size=4, open=True) as pool:
        yield pool


@pytest.fixture
def key(db):
    repo.ensure_account(db, 478, "Test")
    return repo.create_api_key(db, 478, "worker")[1]


def insert(db, key, payload):
    return repo.insert_event(db, key, payload, bytes(32)).id


def finish(pool, event_id):
    with pool.connection() as conn:
        event = repo.claim(conn, event_id)
    with pool.connection() as conn:
        assert processing.complete(conn, event, transform(event.payload))


@pytest.mark.parametrize("order", list(permutations(range(3))))
@pytest.mark.parametrize("values", [(10, 15, 10), (15, 10, 10), (10, 10, 10)])
def test_reconciliation_permutations(db, key, worker_pool, order, values):
    ids = [insert(db, key, {**SAMPLES[0], "Temperature": {"Celsius": value}}) for value in values]
    for index in order:
        finish(worker_pool, ids[index])
    expected = ["stored", *("duplicate" if v == values[0] else "conflict" for v in values[1:])]
    rows = db.execute("""SELECT sensor_outcome, location_outcome, status
                          FROM ingest_events ORDER BY receive_seq""").fetchall()
    assert rows == [
        (expected[0], "stored", "processed"),
        (expected[1], "duplicate", expected[1]),
        (expected[2], "duplicate", expected[2]),
    ]
    assert db.execute(
        "SELECT source_ingest_event_id, temperature FROM sensor_readings"
    ).fetchone() == (ids[0], values[0])
    assert db.execute("SELECT source_ingest_event_id FROM location_readings").fetchone() == (
        ids[0],
    )
    conflicts = db.execute(
        """SELECT losing_ingest_event_id FROM reading_conflicts
                               WHERE kept_ingest_event_id = %s""",
        (ids[0],),
    ).fetchall()
    assert set(conflicts) == {(ids[i],) for i in (1, 2) if values[i] != values[0]}


def test_concurrent_completion_keeps_earliest(db, key, worker_pool):
    ids = [insert(db, key, SAMPLES[i]) for i in (0, 1, 8)]
    with ThreadPoolExecutor(max_workers=3) as threads:
        list(threads.map(lambda event_id: finish(worker_pool, event_id), reversed(ids)))
    assert db.execute("SELECT source_ingest_event_id FROM sensor_readings").fetchone() == (ids[0],)
    assert [repo.event_status(db, event_id) for event_id in ids] == [
        "processed",
        "conflict",
        "conflict",
    ]


def test_samples_and_metadata(db, key, worker_pool):
    ids = [insert(db, key, payload) for payload in SAMPLES]
    for event_id in ids:
        finish(worker_pool, event_id)
    actual = [
        ingestion_body(repo.get_ingestion(db, event_id, 478)).model_dump() for event_id in ids
    ]
    assert [event["status"] for event in actual] == [
        "processed",
        "conflict",
        "processed",
        "processed",
        "rejected",
        "processed",
        "processed",
        "processed",
        "conflict",
        "rejected",
        "processed",
        "processed",
        "rejected",
    ]
    assert actual[0]["metadata"]["probe_temperature"] == "9.94"
    assert actual[0]["metadata"]["shipment_id"] == SAMPLES[0]["ShipmentId"]
    assert actual[1]["conflicts"][0]["differences"]["temperature"] == ["10.08", "10.00"]
    assert actual[9]["errors"]["identity"][0]["code"] == "account_mismatch"
    assert actual[11]["warnings"]


def test_stale_attempt_cannot_complete_or_fail(db, key, worker_pool):
    event_id = insert(db, key, SAMPLES[0])
    first = repo.claim(db, event_id)
    second = repo.claim(db, event_id)
    with worker_pool.connection() as conn:
        assert not processing.complete(conn, first, transform(first.payload))
        assert not repo.mark_failed(conn, event_id, {}, attempt=first.attempts)
    assert db.execute("SELECT count(*) FROM sensor_readings").fetchone() == (0,)
    with worker_pool.connection() as conn:
        assert processing.complete(conn, second, transform(second.payload))


def receive(sqs, url, *, visibility=0, wait=1):
    return sqs.receive_message(
        QueueUrl=url,
        VisibilityTimeout=visibility,
        WaitTimeSeconds=wait,
        MessageSystemAttributeNames=["ApproximateReceiveCount"],
    ).get("Messages", [])


def test_commit_then_redelivery(db, key, worker_pool, sqs, test_queues, monkeypatch):
    event_id = insert(db, key, SAMPLES[0])
    url = test_queues["queue"]
    sqs.send_message(QueueUrl=url, MessageBody=message_body(event_id))
    delete = sqs.delete_message

    def lost_ack(**_):
        raise RuntimeError("ack failed")

    with monkeypatch.context() as patch:
        patch.setattr(sqs, "delete_message", lost_ack)
        [message] = receive(sqs, url)
        with pytest.raises(RuntimeError, match="ack failed"):
            main.handle_message(worker_pool, sqs, url, message, 5)
    assert repo.event_status(db, event_id) == "processed"
    [message] = receive(sqs, url, visibility=10)
    assert sqs.delete_message == delete
    main.handle_message(worker_pool, sqs, url, message, 5)
    assert db.execute("SELECT attempts FROM ingest_events").fetchone() == (1,)
    assert receive(sqs, url) == []


def test_processing_failure_rolls_back_and_goes_to_dlq(
    db, key, worker_pool, sqs, test_queues, monkeypatch
):
    event_id = insert(db, key, SAMPLES[0])
    url = test_queues["queue"]
    sqs.send_message(QueueUrl=url, MessageBody=message_body(event_id))
    complete = processing.complete

    def crash(conn, event, result):
        assert complete(conn, event, result)
        raise RuntimeError("failure before commit")

    with monkeypatch.context() as patch:
        patch.setattr(processing, "complete", crash)
        for attempt in range(1, 6):
            [message] = receive(sqs, url)
            main.handle_message(worker_pool, sqs, url, message, 5)
            assert repo.event_status(db, event_id) == ("failed" if attempt == 5 else "processing")
            assert db.execute("SELECT count(*) FROM sensor_readings").fetchone() == (0,)
    assert receive(sqs, url) == []
    [dead] = receive(sqs, test_queues["dlq"])
    sqs.send_message(QueueUrl=url, MessageBody=dead["Body"])
    [redriven] = receive(sqs, url, visibility=10)
    main.handle_message(worker_pool, sqs, url, redriven, 5)
    assert repo.event_status(db, event_id) == "processed"


def test_sweeper_recovers_only_eligible_rows(db, key, worker_pool, sqs, test_queues):
    received, queued, stranded, recent, exhausted = [insert(db, key, SAMPLES[0]) for _ in range(5)]
    repo.mark_queued(db, queued)
    for event_id in (stranded, recent, exhausted):
        repo.claim(db, event_id)
    db.execute("UPDATE ingest_events SET received_at = now() - interval '3 minutes'")
    db.execute(
        "UPDATE ingest_events SET enqueued_at = now() - interval '16 minutes' WHERE id = %s",
        (queued,),
    )
    db.execute(
        """UPDATE ingest_events SET status_changed_at = now() - interval '16 minutes',
                  processing_started_at = now() - interval '16 minutes'
                  WHERE id = ANY(%s)""",
        ([stranded, recent, exhausted],),
    )
    repo.claim(db, recent)
    db.execute("UPDATE ingest_events SET attempts = 10 WHERE id = %s", (exhausted,))
    url = test_queues["queue"]
    assert sweep(worker_pool, sqs, url) == 4
    assert sweep(worker_pool, sqs, url) == 0
    assert [
        repo.event_status(db, event_id)
        for event_id in (received, queued, stranded, recent, exhausted)
    ] == ["queued", "queued", "queued", "processing", "failed"]
    bodies = set()
    for _ in range(3):
        [message] = receive(sqs, url, visibility=10)
        bodies.add(loads(message["Body"])["ingest_event_id"])
    assert bodies == {str(event_id) for event_id in (received, queued, stranded)}


def test_status_and_conflicts_share_snapshot(db, key, worker_pool):
    first, second = [insert(db, key, SAMPLES[i]) for i in (0, 1)]
    finish(worker_pool, second)

    class CommitAfterStatement:
        def execute(self, query, params):
            cursor = db.execute(query, params)
            if repo.event_status(db, first) == "received":
                finish(worker_pool, first)
            return cursor

    before = repo.get_ingestion(CommitAfterStatement(), second, 478)
    assert before["status"] == "partial" and before["conflicts"] == []
    after = repo.get_ingestion(db, second, 478)
    assert after["status"] == "conflict" and len(after["conflicts"]) == 1


def test_parts_have_independent_winners(db, key, worker_pool):
    first = insert(db, key, SAMPLES[1])  # Invalid location.
    second = insert(db, key, SAMPLES[0])
    finish(worker_pool, second)
    finish(worker_pool, first)
    assert db.execute("SELECT source_ingest_event_id FROM sensor_readings").fetchone() == (first,)
    assert db.execute("SELECT source_ingest_event_id FROM location_readings").fetchone() == (
        second,
    )
    assert repo.get_ingestion(db, second, 478)["location_outcome"] == "stored"
    assert repo.get_ingestion(db, second, 478)["sensor_outcome"] == "conflict"


def test_sweeper_send_failure_does_not_block_later_event(
    db, key, worker_pool, sqs, test_queues, monkeypatch
):
    first, second = [insert(db, key, SAMPLES[0]) for _ in range(2)]
    db.execute("UPDATE ingest_events SET received_at = now() - interval '3 minutes'")
    url = test_queues["queue"]
    send = sqs.send_message
    attempted = []

    def fail_first_event(**kwargs):
        event_id = loads(kwargs["MessageBody"])["ingest_event_id"]
        attempted.append(event_id)
        if event_id == str(first):
            raise EndpointConnectionError(endpoint_url=url)
        return send(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqs, "send_message", fail_first_event)
        assert sweep(worker_pool, sqs, url) == 2
    assert attempted == [str(first), str(second)]
    assert repo.event_status(db, first) == "received"
    assert repo.event_status(db, second) == "queued"
    [message] = receive(sqs, url, visibility=10)
    assert loads(message["Body"])["ingest_event_id"] == str(second)

    assert sweep(worker_pool, sqs, url) == 1
    [message] = receive(sqs, url, visibility=10)
    assert loads(message["Body"])["ingest_event_id"] == str(first)
    main.handle_message(worker_pool, sqs, url, message, 5)
    assert repo.event_status(db, first) == "processed"


@pytest.mark.parametrize("validity", tuple(product(range(4), repeat=3)))
def test_reconciliation_is_order_independent_with_mixed_parts(db, key, worker_pool, validity):
    """Exhaust all validity masks and delivery orders for three incoming events."""
    baseline = None
    for run, order in enumerate(permutations(range(3))):
        timestamp = SAMPLES[0]["EntryTimeEpoch"] + run
        ids = [
            insert(
                db,
                key,
                {
                    **SAMPLES[0],
                    "EntryTimeEpoch": timestamp,
                    "Temperature": {"Celsius": [10, 15, 10][index]} if mask & 1 else {},
                    "Location": {**SAMPLES[0]["Location"], "Latitude": [40, 40, 41][index]}
                    if mask & 2
                    else {},
                },
            )
            for index, mask in enumerate(validity)
        ]
        for index in order:
            finish(worker_pool, ids[index])

        outcomes = db.execute(
            """SELECT status, sensor_outcome, location_outcome
               FROM ingest_events WHERE id = ANY(%s) ORDER BY receive_seq""",
            (ids,),
        ).fetchall()
        reading_query = """
            SELECT source_ingest_event_id,
                   to_jsonb(r) - ARRAY['id', 'source_ingest_event_id', 'source_receive_seq',
                                      'timestamp_ms', 'recorded_at', 'created_at', 'updated_at']
            FROM {} r WHERE timestamp_ms = %s
        """
        readings = []
        for part, mask in (("sensor", 1), ("location", 2)):
            row = db.execute(
                sql.SQL(reading_query).format(sql.Identifier(f"{part}_readings")), (timestamp,)
            ).fetchone()
            winner = next((index for index, valid in enumerate(validity) if valid & mask), None)
            assert (ids.index(row[0]) if row else None) == winner
            readings.append(row[1] if row else None)
        snapshot = (outcomes, readings)
        if baseline is None:
            baseline = snapshot
        assert snapshot == baseline


def test_read_timeout_covers_long_poll_without_extending_sweeper_sends(settings):
    settings = settings.model_copy(update={"sqs_timeout_seconds": 3})
    with_consumer_wait = make_sqs_client(settings, receive_wait_seconds=main.RECEIVE_WAIT_SECONDS)
    sweeper = make_sqs_client(settings)
    try:
        assert with_consumer_wait.meta.config.read_timeout == main.RECEIVE_WAIT_SECONDS + 5
        assert sweeper.meta.config.read_timeout == 3
    finally:
        with_consumer_wait.close()
        sweeper.close()
