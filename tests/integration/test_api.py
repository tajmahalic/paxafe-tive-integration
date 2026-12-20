"""HTTP tests: the real app against the local test Postgres and test queue (TEST_MATRIX
"HTTP and authentication"). Expected bodies are written out by hand."""

from __future__ import annotations

import json
import logging
from decimal import Decimal as D
from threading import Event
from time import monotonic
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.api import webhook
from app.api.main import create_app
from app.db import repo
from app.transform import loads, transform
from tests.conftest import FIXTURES

LIMIT = 65_536
SAMPLE_1 = json.loads((FIXTURES / "sample-tive-payloads.json").read_text())["payloads"][0][
    "payload"
]


@pytest.fixture()
def api_settings(settings, migrated_url, test_queues):
    return settings.model_copy(
        update={"database_url": migrated_url, "sqs_queue_url": test_queues["queue"]}
    )


@pytest.fixture()
def client(api_settings, db):
    with TestClient(create_app(api_settings)) as c:
        yield c


@pytest.fixture()
def keys(db):
    """{'478': key, '999': key} and a revoked key for 478."""
    out = {}
    for account in (478, 999):
        repo.ensure_account(db, account, f"Account {account}")
        out[str(account)], _ = repo.create_api_key(db, account, "test")
    out["revoked"], record = repo.create_api_key(db, 478, "old")
    db.execute("UPDATE api_keys SET revoked_at = now() WHERE id = %s", (record.id,))
    return out


def post(client, body, key, **headers):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    hdrs = {"content-type": "application/json", **headers}
    if key is not None:
        hdrs["x-api-key"] = key
    return client.post("/api/webhook/tive", content=data, headers=hdrs)


def stored(db) -> int:
    return db.execute("SELECT count(*) FROM ingest_events").fetchone()[0]


def queued_ids(sqs, queue_url) -> list[str]:
    messages = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=1)
    return [json.loads(m["Body"])["ingest_event_id"] for m in messages.get("Messages", [])]


# --- accepted --------------------------------------------------------------------


def test_a_sample_is_accepted_stored_and_queued(client, keys, db, sqs, test_queues):
    r = post(client, SAMPLE_1, keys["478"])
    assert r.status_code == 202
    body = r.json()
    event_id = body["ingest_event_id"]
    assert body == {
        "ingest_event_id": event_id,
        "status": "queued",
        "status_url": f"/api/ingestions/{event_id}",
    }
    UUID(event_id)
    assert r.headers["x-request-id"]
    row = db.execute(
        "SELECT status, account_id, payload FROM ingest_events WHERE id = %s", (event_id,)
    ).fetchone()
    assert row[0] == "queued" and row[1] == 478
    assert row[2]["Temperature"]["Celsius"] == D("10.078125")  # stored exactly
    assert queued_ids(sqs, test_queues["queue"]) == [event_id]  # only the id is sent


def test_the_key_decides_the_account_not_the_payload(client, keys, db):
    r = post(client, {**SAMPLE_1, "AccountId": 999}, keys["478"])
    assert r.status_code == 202  # content is checked by the worker (ADR-020), not here
    event_id = r.json()["ingest_event_id"]
    assert db.execute("SELECT account_id FROM ingest_events").fetchone()[0] == 478
    assert (
        client.get(f"/api/ingestions/{event_id}", headers={"x-api-key": keys["999"]}).status_code
        == 404
    )


def test_any_content_type_is_accepted(client, keys):
    assert post(client, SAMPLE_1, keys["478"], **{"content-type": "text/plain"}).status_code == 202


def test_exactly_the_limit_is_accepted(client, keys):
    body = b'{"pad": "' + b"x" * (LIMIT - 11) + b'"}'
    assert len(body) == LIMIT
    assert post(client, body, keys["478"]).status_code == 202


def test_the_same_payload_hashes_the_same_whatever_its_key_order(client, keys, db):
    post(client, b'{"a": 1, "b": 2.50}', keys["478"])
    post(client, b'{"b": 2.50,   "a": 1}', keys["478"])
    hashes = db.execute("SELECT DISTINCT payload_sha256 FROM ingest_events").fetchall()
    assert len(hashes) == 1 and stored(db) == 2  # resends are stored; the hash finds them


# --- refused: nothing stored -------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "code"),
    [
        (None, "missing_api_key"),
        ("", "missing_api_key"),
        ("pxk_unknown", "invalid_api_key"),
        ("revoked", "invalid_api_key"),
    ],
)
def test_bad_keys_get_401(client, keys, db, key, code):
    r = post(client, SAMPLE_1, keys.get(key, key))
    assert r.status_code == 401
    assert r.json()["error"]["code"] == code
    assert stored(db) == 0


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"", "invalid_json"),
        (b"{not json", "invalid_json"),
        (b"[1, 2]", "not_an_object"),
        (b'"a string"', "not_an_object"),
        (b"null", "not_an_object"),
        (b'{"a": NaN}', "invalid_json"),
        (b'{"a": 1, "a": 2}', "invalid_json"),  # duplicate key
        (b"\xff\xfe{}", "invalid_json"),  # not UTF-8
        (b'{"a": "x\\u0000y"}', "unstorable_text"),
        (b'{"a\\u0000": 1}', "unstorable_text"),
        (b'{"a": "\\ud800"}', "unstorable_text"),
        (b'{"a": 1e999999}', "number_out_of_range"),
        (b'{"a": 1e-999999}', "number_out_of_range"),
        (b'{"a": ' + b"[" * 65 + b"]" * 65 + b"}", "too_deep"),
        (b'{"a": ' + b"[" * 30000 + b"]" * 30000 + b"}", "too_deep"),  # parser's own limit
    ],
)
def test_bad_bodies_get_400(client, keys, db, body, code):
    r = post(client, body, keys["478"])
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == code
    assert stored(db) == 0


def test_nesting_at_the_limit_is_accepted(client, keys):
    body = b'{"a": ' + b"[" * 63 + b"]" * 63 + b"}"  # the object plus 63 lists: 64 levels
    assert post(client, body, keys["478"]).status_code == 202


def test_one_byte_over_the_limit_gets_413(client, keys, db):
    body = b'{"pad": "' + b"x" * (LIMIT - 10) + b'"}'
    assert len(body) == LIMIT + 1
    r = post(client, body, keys["478"])
    assert r.status_code == 413 and r.json()["error"]["code"] == "body_too_large"
    assert stored(db) == 0


def test_a_chunked_body_over_the_limit_gets_413(client, keys, db):
    """No Content-Length: the limit is enforced while reading the stream."""

    def chunks():
        yield b'{"pad": "'
        for _ in range(LIMIT // 1024 + 1):
            yield b"x" * 1024
        yield b'"}'

    r = client.post("/api/webhook/tive", content=chunks(), headers={"x-api-key": keys["478"]})
    assert r.status_code == 413
    assert stored(db) == 0


def test_the_key_is_checked_before_the_body(client, db):
    r = post(client, b"x" * (LIMIT + 1), None)
    assert r.status_code == 401


# --- infrastructure failures --------------------------------------------------------


def test_queue_down_still_accepts_as_received(api_settings, keys, db):
    """SQS unreachable after the commit: 202 `received`; the sweeper (Phase 4) enqueues it."""
    down = api_settings.model_copy(
        update={
            "aws_endpoint_url": "http://127.0.0.1:1",
            "sqs_queue_url": "http://127.0.0.1:1/000000000000/tive-ingest-test",
            "sqs_timeout_seconds": 0.5,
        }
    )
    with TestClient(create_app(down)) as client:
        r = post(client, SAMPLE_1, keys["478"])
        assert r.status_code == 202
        assert r.json()["status"] == "received"
        polled = client.get(r.json()["status_url"], headers={"x-api-key": keys["478"]})
        assert polled.json()["status"] == "received"
    assert db.execute("SELECT status FROM ingest_events").fetchone()[0] == "received"


def test_slow_queue_returns_pollable_id_within_sender_deadline(client, keys, db, monkeypatch):
    entered, release = Event(), Event()

    def slow_send(**kwargs):
        entered.set()
        release.wait(12)

    monkeypatch.setattr(client.app.state.sqs, "send_message", slow_send)
    started = monotonic()
    try:
        response = post(client, SAMPLE_1, keys["478"])
        assert monotonic() - started < 10
        assert entered.is_set()
        assert response.status_code == 202
        body = response.json()
        assert body["status"] == "received"
        event_id = UUID(body["ingest_event_id"])
        assert body["status_url"] == f"/api/ingestions/{event_id}"
        assert db.execute(
            "SELECT status FROM ingest_events WHERE id = %s", (event_id,)
        ).fetchone() == ("received",)
        polled = client.get(body["status_url"], headers={"x-api-key": keys["478"]})
        assert polled.status_code == 200
        assert polled.json()["status"] == "received"
    finally:
        release.set()


def test_database_down_gets_503(api_settings):
    down = api_settings.model_copy(
        update={
            "database_url": "postgresql://paxafe:paxafe@127.0.0.1:1/paxafe_test",
            "db_timeout_seconds": 0.5,
        }
    )
    with TestClient(create_app(down)) as client:
        r = post(client, SAMPLE_1, "pxk_anything")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "database_unavailable"
        assert client.get("/health").status_code == 503
        assert (
            client.get(f"/api/ingestions/{UUID(int=1)}", headers={"x-api-key": "k"}).status_code
            == 503
        )


def test_database_failing_at_the_insert_gets_503_and_nothing_is_sent(
    client, keys, db, sqs, test_queues, monkeypatch
):
    def broken(*args, **kwargs):
        raise psycopg.OperationalError("connection lost")

    monkeypatch.setattr(repo, "insert_event", broken)
    r = post(client, SAMPLE_1, keys["478"])
    assert r.status_code == 503
    assert stored(db) == 0
    assert queued_ids(sqs, test_queues["queue"]) == []


def test_a_worker_claiming_before_the_queued_update_is_not_undone(client, keys, db, monkeypatch):
    """The worker gets the SQS message before the webhook's T2 runs (ARCHITECTURE §11).
    The webhook still answers `queued` (the send succeeded) and T2 changes nothing."""
    real_publish = webhook._publish

    def publish_then_worker_claims(request, event):
        sent = real_publish(request, event)
        with psycopg.connect(request.app.state.settings.database_url, autocommit=True) as conn:
            assert repo.claim(conn, event.id) is not None
        return sent

    monkeypatch.setattr(webhook, "_publish", publish_then_worker_claims)
    r = post(client, SAMPLE_1, keys["478"])
    assert r.status_code == 202 and r.json()["status"] == "queued"
    row = db.execute("SELECT status, attempts FROM ingest_events").fetchone()
    assert row == ("processing", 1)
    polled = client.get(r.json()["status_url"], headers={"x-api-key": keys["478"]}).json()
    assert polled["status"] == "processing" and polled["attempts"] == 1


# --- status endpoint ------------------------------------------------------------------


def test_status_of_a_pending_event(client, keys):
    event_id = post(client, SAMPLE_1, keys["478"]).json()["ingest_event_id"]
    r = client.get(f"/api/ingestions/{event_id}", headers={"x-api-key": keys["478"]})
    assert r.status_code == 200
    body = r.json()
    for stamp in ("received_at", "status_changed_at"):
        assert body.pop(stamp).endswith("Z")
    assert body == {
        "ingest_event_id": event_id,
        "status": "queued",
        "attempts": 0,
        "outcomes": None,
        "errors": {"identity": [], "sensor": [], "location": [], "processing": []},
        "warnings": [],
        "sensor": None,
        "location": None,
        "metadata": {"probe_temperature": None, "shipment_id": None, "public_shipment_id": None},
        "conflicts": [],
    }


@pytest.mark.parametrize("event_id", [str(UUID(int=7)), "not-a-uuid", "1"])
def test_unknown_or_malformed_ids_get_404(client, keys, event_id):
    r = client.get(f"/api/ingestions/{event_id}", headers={"x-api-key": keys["478"]})
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_another_accounts_event_looks_unknown(client, keys):
    event_id = post(client, SAMPLE_1, keys["478"]).json()["ingest_event_id"]
    other = client.get(f"/api/ingestions/{event_id}", headers={"x-api-key": keys["999"]})
    unknown = client.get(f"/api/ingestions/{UUID(int=7)}", headers={"x-api-key": keys["999"]})
    assert other.status_code == unknown.status_code == 404
    assert other.json()["error"] == unknown.json()["error"]


@pytest.mark.parametrize("key", [None, "pxk_unknown", "revoked"])
def test_status_needs_a_valid_key(client, keys, key):
    event_id = post(client, SAMPLE_1, keys["478"]).json()["ingest_event_id"]
    headers = {} if key is None else {"x-api-key": keys.get(key, key)}
    assert client.get(f"/api/ingestions/{event_id}", headers=headers).status_code == 401


def test_status_shows_errors_by_part_outcomes_records_and_conflicts(client, keys, db):
    """Phase 4 writes these; here they are written directly to check the response shape."""
    first = post(client, SAMPLE_1, keys["478"]).json()["ingest_event_id"]
    event_id = post(client, SAMPLE_1, keys["478"]).json()["ingest_event_id"]
    # A complete px record, as the worker stores it, with trailing-zero decimals to check.
    built = transform(loads(json.dumps(SAMPLE_1))).sensor
    record = built.model_copy(
        update={
            "temperature": D("10.08"),
            "accelerometer": built.accelerometer.model_copy(update={"magnitude": D("0.990")}),
        }
    )
    sensor = record.model_dump()
    errors = [
        {"part": "location", "code": "out_of_range", "field": "Location.Latitude",
         "message": "95 is above the maximum 90", "raw": D("95.0")},
        {"code": "unexpected", "message": "boom"},
    ]  # fmt: skip
    db.execute(
        """UPDATE ingest_events SET sensor_outcome = 'conflict', location_outcome = 'invalid',
           errors = %s, sensor_data = %s WHERE id = %s""",
        (psycopg.types.json.Jsonb(errors), psycopg.types.json.Jsonb(sensor), event_id),
    )
    db.execute(
        """INSERT INTO reading_conflicts (part, account_id, provider, device_imei, timestamp_ms,
           kept_ingest_event_id, losing_ingest_event_id, differences)
           VALUES ('sensor', 478, 'Tive', '863257063350583', 1739215646000, %s, %s, %s)""",
        (first, event_id, psycopg.types.json.Jsonb({"temperature": ["10.08", "10.00"]})),
    )
    r = client.get(f"/api/ingestions/{event_id}", headers={"x-api-key": keys["478"]})
    body = r.json()
    assert body["outcomes"] == {"sensor": "conflict", "location": "invalid"}
    assert body["errors"] == {
        "identity": [],
        "sensor": [],
        "location": [
            {"code": "out_of_range", "field": "Location.Latitude",
             "message": "95 is above the maximum 90", "raw": 95.0}
        ],
        "processing": [{"code": "unexpected", "message": "boom"}],
    }  # fmt: skip
    assert body["sensor"] == json.loads(record.model_dump_json())
    assert body["sensor"]["temperature"] == 10.08
    assert body["sensor"]["accelerometer"]["magnitude"] == 0.99
    assert '"magnitude": 0.990' in r.text  # written exactly, not via float
    assert '"raw": 95.0' in r.text
    [conflict] = body["conflicts"]
    assert conflict["kept_ingest_event_id"] == first
    assert conflict["losing_ingest_event_id"] == event_id
    assert conflict["differences"] == {"temperature": ["10.08", "10.00"]}


# --- health and logs -----------------------------------------------------------------


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "database": "ok"}


def test_keys_never_reach_logs_or_responses(client, keys, caplog):
    caplog.set_level(logging.DEBUG)
    key = keys["478"]
    responses = [
        post(client, SAMPLE_1, key),
        post(client, b"[]", key),
        post(client, SAMPLE_1, key + "x"),
    ]
    responses.append(client.get(responses[0].json()["status_url"], headers={"x-api-key": key}))
    for r in responses:
        assert key not in r.text and key not in str(r.headers)
    logged = "\n".join(caplog.messages) + "\n".join(str(rec.__dict__) for rec in caplog.records)
    assert key not in logged
    assert key[:12] in logged  # the prefix is logged, so requests can be traced to a key


def test_every_log_line_of_a_request_carries_its_request_id(client, keys, caplog):
    caplog.set_level(logging.INFO)
    r = post(client, SAMPLE_1, keys["478"])
    rid = r.headers["x-request-id"]
    from app.logs import JsonFormatter

    lines = [json.loads(JsonFormatter().format(rec)) for rec in caplog.records
             if rec.name.startswith("app.")]  # fmt: skip
    assert {line["message"] for line in lines} >= {"webhook accepted", "request"}
    assert all(line["request_id"] == rid for line in lines)


def test_worker_results_are_available_to_sender(client, keys, sqs, test_queues):
    from app.worker.main import handle_message

    response = post(client, SAMPLE_1, keys["478"])
    assert response.status_code == 202
    url = test_queues["queue"]
    [message] = sqs.receive_message(
        QueueUrl=url,
        WaitTimeSeconds=1,
        MessageSystemAttributeNames=["ApproximateReceiveCount"],
    )["Messages"]
    handle_message(client.app.state.pool, sqs, url, message, 5)
    polled = client.get(response.json()["status_url"], headers={"x-api-key": keys["478"]})
    assert polled.status_code == 200
    body = polled.json()
    assert body["status"] == "processed"
    assert body["outcomes"] == {"sensor": "stored", "location": "stored"}
    assert body["sensor"]["temperature"] == 10.08
    assert body["location"]["device_id"] == SAMPLE_1["DeviceName"]
    assert body["metadata"]["probe_temperature"] == "9.94"
