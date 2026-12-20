"""Real HTTP responses checked against the generated OpenAPI document.

Every body is validated with jsonschema against the schema OpenAPI documents for that
route and status code, and the status code must be one OpenAPI lists. The sensor and
location records are also validated against the supplied px JSON Schemas, and their
numbers are compared digit for digit with what Postgres stored.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from psycopg_pool import ConnectionPool

from app.api.main import create_app
from app.db import processing, repo
from app.transform import loads, transform
from tests.conftest import FIXTURES

SAMPLES = json.loads((FIXTURES / "sample-tive-payloads.json").read_text())["payloads"]
PX_SCHEMAS = {
    "sensor": json.loads((FIXTURES / "px-sensor-schema.json").read_text()),
    "location": json.loads((FIXTURES / "px-location-schema.json").read_text()),
}
WEBHOOK = ("/api/webhook/tive", "post")
STATUS = ("/api/ingestions/{event_id}", "get")
HEALTH = ("/health", "get")
TERMINAL = {"processed", "partial", "duplicate", "conflict", "rejected", "failed"}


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
def spec(client) -> dict:
    return client.get("/openapi.json").json()


@pytest.fixture()
def key(db) -> str:
    repo.ensure_account(db, 478, "Account 478")
    return repo.create_api_key(db, 478, "contracts")[0]


@pytest.fixture()
def worker_pool(db, migrated_url):
    with ConnectionPool(migrated_url, min_size=1, max_size=2, open=True) as pool:
        yield pool


def check(spec: dict, route: tuple[str, str], response) -> dict:
    """The status code is documented for the route, and the body matches its schema."""
    path, method = route
    responses = spec["paths"][path][method]["responses"]
    code = str(response.status_code)
    assert code in responses, f"{method.upper()} {path} sent undocumented {code}"
    schema = responses[code]["content"]["application/json"]["schema"]
    validator = Draft202012Validator(
        {**schema, "components": spec["components"]}, format_checker=FormatChecker()
    )
    body = response.json()
    errors = sorted(validator.iter_errors(body), key=lambda e: list(e.path))
    assert not errors, [f"{list(e.path)}: {e.message}" for e in errors]
    return body


def post(client, payload, key, **headers):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    hdrs = {"content-type": "application/json", **headers}
    if key is not None:
        hdrs["x-api-key"] = key
    return client.post("/api/webhook/tive", content=data, headers=hdrs)


def process(pool, event_id: str) -> None:
    with pool.connection() as conn:
        event = repo.claim(conn, event_id)
    with pool.connection() as conn:
        assert processing.complete(conn, event, transform(event.payload))


def same_exact(sent: Any, stored: Any, where: str = "") -> None:
    """Equal values, and each Decimal written with the same digits (10.50 stays 10.50)."""
    if isinstance(stored, dict):
        assert isinstance(sent, dict) and set(sent) == set(stored), where
        for name in stored:
            same_exact(sent[name], stored[name], f"{where}.{name}")
    elif isinstance(stored, Decimal) or isinstance(sent, Decimal):
        assert str(sent) == str(stored), where
    else:
        assert type(sent) is type(stored) and sent == stored, where


def test_every_sample_matches_the_documented_schemas_before_and_after_processing(
    client, spec, key, db, worker_pool
):
    ids = []
    for sample in SAMPLES:
        r = post(client, sample["payload"], key)
        accepted = check(spec, WEBHOOK, r)
        assert r.status_code == 202
        assert accepted["status_url"] == f"/api/ingestions/{accepted['ingest_event_id']}"
        ids.append(accepted["ingest_event_id"])

        pending = check(spec, STATUS, client.get(accepted["status_url"], headers=auth(key)))
        assert pending["status"] in ("received", "queued")
        assert pending["outcomes"] is None and pending["sensor"] is None
        assert pending["location"] is None and pending["conflicts"] == []
        assert pending["errors"] == {"identity": [], "sensor": [], "location": [], "processing": []}
        assert set(pending["metadata"].values()) == {None}

    for event_id in ids:
        process(worker_pool, event_id)

    seen = {"sensor": 0, "location": 0, "conflicts": 0, "warnings": 0, "errors": 0}
    for event_id in ids:
        r = client.get(f"/api/ingestions/{event_id}", headers=auth(key))
        body = check(spec, STATUS, r)
        assert body["status"] in TERMINAL
        stored = repo.get_ingestion(db, event_id, 478)
        exact = loads(r.content)  # the response text, numbers read as exact Decimals
        for part in ("sensor", "location"):
            if body[part] is None:
                assert stored[f"{part}_data"] is None
                continue
            seen[part] += 1
            Draft202012Validator(PX_SCHEMAS[part]).validate(body[part])
            same_exact(exact[part], stored[f"{part}_data"], part)
        seen["conflicts"] += len(body["conflicts"])
        seen["warnings"] += len(body["warnings"])
        seen["errors"] += sum(len(group) for group in body["errors"].values())
    # The samples exercise every nested shape at least once.
    assert all(seen.values()), seen


def auth(key: str) -> dict[str, str]:
    return {"x-api-key": key}


def test_error_bodies_match_the_documented_schema(client, spec, key, api_settings):
    cases = [
        (post(client, SAMPLES[0]["payload"], None), WEBHOOK, 401, "missing_api_key"),
        (post(client, SAMPLES[0]["payload"], "pxk_wrong"), WEBHOOK, 401, "invalid_api_key"),
        (post(client, b"{", key), WEBHOOK, 400, "invalid_json"),
        (post(client, b"[]", key), WEBHOOK, 400, "not_an_object"),
        (post(client, b'{"a": "\\u0000"}', key), WEBHOOK, 400, "unstorable_text"),
        (post(client, b'{"a": 1e999999}', key), WEBHOOK, 400, "number_out_of_range"),
        (
            post(client, b" " * (api_settings.max_body_bytes + 1), key),
            WEBHOOK,
            413,
            "body_too_large",
        ),
        (client.get("/api/ingestions/x"), STATUS, 401, "missing_api_key"),
        (client.get("/api/ingestions/not-a-uuid", headers=auth(key)), STATUS, 404, "not_found"),
        (
            client.get("/api/ingestions/00000000-0000-0000-0000-000000000000", headers=auth(key)),
            STATUS,
            404,
            "not_found",
        ),
    ]
    for response, route, code, error in cases:
        body = check(spec, route, response)
        assert (response.status_code, body["error"]["code"]) == (code, error)
        assert body["request_id"] == response.headers["x-request-id"]


def test_health_matches_the_documented_schema(client, spec):
    assert check(spec, HEALTH, client.get("/health")) == {"status": "ok", "database": "ok"}


def test_an_unreachable_database_gives_the_documented_503_bodies(settings, test_queues, spec):
    down = settings.model_copy(
        update={
            "database_url": "postgresql://paxafe:paxafe@127.0.0.1:1/paxafe_test",
            "sqs_queue_url": test_queues["queue"],
            "db_timeout_seconds": 0.5,
        }
    )
    with TestClient(create_app(down)) as client:
        health = client.get("/health")
        assert check(spec, HEALTH, health) == {"status": "unavailable", "database": "unreachable"}
        assert health.status_code == 503
        for route, response in [
            (WEBHOOK, post(client, SAMPLES[0]["payload"], "pxk_any")),
            (STATUS, client.get("/api/ingestions/x", headers=auth("pxk_any"))),
        ]:
            body = check(spec, route, response)
            assert response.status_code == 503
            assert body["error"]["code"] == "database_unavailable"


def test_the_mock_sender_can_still_read_every_response(client, key, worker_pool):
    """The sender (paxafe-mock-sender, src/lib/contract.ts) parses these bodies
    defensively. Its rules, restated here because the repos share no code:

    - 202: `ingest_event_id` is a UUID string; `status` and `status_url` are strings;
    - status: `status` is a string; polling stops at the settled statuses below;
    - `errors` is an object of lists (or one list); each issue has string fields;
    - `outcomes` is null or an object of strings or nulls.
    """
    settled = {"processed", "partial", "duplicate", "conflict", "rejected", "failed"}
    accepted = post(client, SAMPLES[0]["payload"], key).json()
    assert isinstance(accepted["status"], str) and isinstance(accepted["status_url"], str)
    assert len(accepted["ingest_event_id"]) == 36
    pending = client.get(accepted["status_url"], headers=auth(key)).json()
    assert pending["status"] not in settled
    process(worker_pool, accepted["ingest_event_id"])
    body = client.get(accepted["status_url"], headers=auth(key)).json()
    assert body["status"] in settled
    assert isinstance(body["errors"], dict)
    for issues in body["errors"].values():
        assert isinstance(issues, list)
        for issue in issues:
            assert all(isinstance(issue[k], str) for k in ("code", "message"))
    assert all(v is None or isinstance(v, str) for v in body["outcomes"].values())
    assert isinstance(body["sensor"], dict) and isinstance(body["location"], dict)


def test_a_stored_record_that_breaks_the_px_contract_is_not_served(client, key, db, api_settings):
    """A record the transformer could not have built fails loudly instead of reaching a
    client: the request is a 500, and the row is untouched."""
    event_id = post(client, SAMPLES[0]["payload"], key).json()["ingest_event_id"]
    db.execute(
        "UPDATE ingest_events SET sensor_data = %s WHERE id = %s",
        (psycopg.types.json.Jsonb({"temperature": "10.5"}), event_id),
    )
    with TestClient(create_app(api_settings), raise_server_exceptions=False) as c:
        assert c.get(f"/api/ingestions/{event_id}", headers=auth(key)).status_code == 500
