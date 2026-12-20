"""The OpenAPI document and the response models, checked against independent sources.

Expected values come from outside the code under test: the supplied px JSON Schemas and
samples, the database's CHECK constraints in migrations/, and the error codes raised in
app/api/. The HTTP bodies themselves are checked against the OpenAPI schemas in
tests/integration/test_api_contracts.py.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import get_args
from uuid import UUID

import pytest

from app.api import models
from app.api.examples import TIVE_EXAMPLES
from app.api.main import create_app
from app.config import Settings
from app.db.jsonb import exact_dumps
from app.transform import LocationRecord, SensorRecord
from tests.conftest import FIXTURES

ROOT = Path(__file__).resolve().parents[2]
SUPPLIED_SAMPLES = json.loads((FIXTURES / "sample-tive-payloads.json").read_text())["payloads"]
PX_SCHEMAS = {
    "SensorRecord": json.loads((FIXTURES / "px-sensor-schema.json").read_text()),
    "LocationRecord": json.loads((FIXTURES / "px-location-schema.json").read_text()),
}
WEBHOOK = ("/api/webhook/tive", "post")
STATUS = ("/api/ingestions/{event_id}", "get")
HEALTH = ("/health", "get")


@pytest.fixture(scope="module")
def spec() -> dict:
    settings = Settings(
        database_url="postgresql://unused@localhost/unused",
        sqs_queue_url="http://localhost:9324/000000000000/unused",
        _env_file=None,
    )
    return create_app(settings).openapi()


def operation(spec: dict, route: tuple[str, str]) -> dict:
    path, method = route
    return spec["paths"][path][method]


def component(spec: dict, name: str) -> dict:
    return spec["components"]["schemas"][name]


def response_ref(spec: dict, route: tuple[str, str], code: str) -> str:
    schema = operation(spec, route)["responses"][code]["content"]["application/json"]["schema"]
    return schema["$ref"].rsplit("/", 1)[1]


# --- status codes and authentication --------------------------------------------


@pytest.mark.parametrize(
    ("route", "codes", "body"),
    [
        (WEBHOOK, {"202", "400", "401", "413", "503"}, "WebhookResponse"),
        (STATUS, {"200", "401", "404", "503"}, "IngestionStatusResponse"),
        (HEALTH, {"200", "503"}, "HealthResponse"),
    ],
)
def test_each_route_documents_exactly_the_status_codes_it_sends(spec, route, codes, body):
    responses = operation(spec, route)["responses"]
    assert set(responses) == codes  # in particular no FastAPI default 422
    success = min(codes)
    assert response_ref(spec, route, success) == body
    for code in codes - {success}:
        expected = "HealthResponse" if route == HEALTH else "ErrorResponse"
        assert response_ref(spec, route, code) == expected


def test_the_api_key_header_is_the_only_security_scheme(spec):
    assert spec["components"]["securitySchemes"] == {
        "ApiKey": {
            "type": "apiKey",
            "in": "header",
            "name": "x-api-key",
            "description": "An API key issued for one account. The key decides the account.",
        }
    }
    assert operation(spec, WEBHOOK)["security"] == [{"ApiKey": []}]
    assert operation(spec, STATUS)["security"] == [{"ApiKey": []}]
    assert "security" not in operation(spec, HEALTH)


def test_the_key_header_is_not_also_documented_as_a_parameter(spec):
    for route in (WEBHOOK, STATUS):
        names = [p["name"].lower() for p in operation(spec, route).get("parameters", [])]
        assert "x-api-key" not in names


def test_every_error_code_the_api_raises_is_in_the_contract():
    raised = set()
    for source in (ROOT / "app" / "api").glob("*.py"):
        text = source.read_text()
        raised |= set(re.findall(r'ApiError\(\s*\d{3},\s*"([a-z_]+)"', text))
        raised |= set(re.findall(r'error_response\(\s*\d{3},\s*"([a-z_]+)"', text))
    assert raised == set(get_args(models.ErrorCode))


# --- enums from the database ------------------------------------------------------


def check_values(column: str) -> set[str]:
    sql = (ROOT / "migrations" / "001_init.sql").read_text()
    match = re.search(rf"\b{column}\b[^\n]*CHECK \({column}\s+IN \(([^)]*)\)", sql, re.S)
    assert match, column
    return set(re.findall(r"'([a-z]+)'", match.group(1)))


def test_status_and_outcome_enums_match_the_database(spec):
    statuses = set(component(spec, "IngestionStatusResponse")["properties"]["status"]["enum"])
    assert statuses == check_values("status")
    assert set(models.PENDING_STATUSES) | set(models.TERMINAL_STATUSES) == statuses
    assert not set(models.PENDING_STATUSES) & set(models.TERMINAL_STATUSES)
    for part in ("sensor", "location"):
        enum = set(component(spec, "Outcomes")["properties"][part]["enum"])
        assert enum == check_values(f"{part}_outcome")


def test_the_webhook_reports_only_the_two_hand_off_statuses(spec):
    assert component(spec, "WebhookResponse")["properties"]["status"]["enum"] == [
        "queued",
        "received",
    ]


# --- nested px records -----------------------------------------------------------


def nullable(schema: dict) -> bool:
    if "anyOf" in schema:
        return any(option.get("type") == "null" for option in schema["anyOf"])
    kind = schema.get("type")
    return kind == "null" or (isinstance(kind, list) and "null" in kind)


def base_type(schema: dict) -> str | None:
    options = schema.get("anyOf", [schema])
    for option in options:
        if "$ref" in option:
            return "object"
        kind = option.get("type")
        kinds = kind if isinstance(kind, list) else [kind]
        for k in kinds:
            if k not in (None, "null"):
                return k
    return None


def compare(spec: dict, ours: dict, px: dict, where: str) -> None:
    assert set(ours["properties"]) == set(px["properties"]), where
    # The API always sends every key (null when absent), so each one is documented as
    # required; the px schema requires only some. Every px-required key must be required.
    assert set(px.get("required", [])) <= set(ours.get("required", [])), where
    assert set(ours.get("required", [])) == set(ours["properties"]), where
    for name, px_field in px["properties"].items():
        our_field = ours["properties"][name]
        assert nullable(our_field) == nullable(px_field), f"{where}.{name} nullability"
        px_type = base_type(px_field)
        our_type = base_type(our_field)
        assert our_type == ("number" if px_type == "number" else px_type), f"{where}.{name}"
        if px_type == "object":
            ref = next(o["$ref"] for o in our_field.get("anyOf", [our_field]) if "$ref" in o)
            nested_px = next(
                (o for o in px_field.get("anyOf", [px_field]) if o.get("type") != "null"),
                px_field,
            )
            if "properties" in nested_px:
                compare(spec, component(spec, ref.rsplit("/", 1)[1]), nested_px, f"{where}.{name}")


@pytest.mark.parametrize("name", ["SensorRecord", "LocationRecord"])
def test_swagger_shows_the_px_records_field_for_field(spec, name):
    """The documented sensor/location schemas are the supplied px schemas: same fields,
    required keys, nullability and base types (numbers are numbers, never strings)."""
    field = "sensor" if name == "SensorRecord" else "location"
    prop = component(spec, "IngestionStatusResponse")["properties"][field]
    refs = [o["$ref"] for o in prop["anyOf"] if "$ref" in o]
    assert refs == [f"#/components/schemas/{name}"]
    assert nullable(prop)
    compare(spec, component(spec, name), PX_SCHEMAS[name], name)


def test_the_status_response_reuses_the_transform_models():
    fields = models.IngestionStatusResponse.model_fields
    assert set(get_args(fields["sensor"].annotation)) == {SensorRecord, type(None)}
    assert set(get_args(fields["location"].annotation)) == {LocationRecord, type(None)}


# --- request examples --------------------------------------------------------------


def test_request_examples_are_the_supplied_samples_verbatim(spec):
    for number, summary, payload in TIVE_EXAMPLES.values():
        supplied = SUPPLIED_SAMPLES[number - 1]
        assert summary == supplied["name"]
        assert payload == supplied["payload"]
    content = operation(spec, WEBHOOK)["requestBody"]["content"]["application/json"]
    assert content["schema"]["type"] == "object"
    assert {name: e["value"] for name, e in content["examples"].items()} == {
        name: payload for name, (_, _, payload) in TIVE_EXAMPLES.items()
    }


# --- serialization: exact numbers, same strings ---------------------------------------


def pending_body(**overrides) -> dict:
    body = {
        "ingest_event_id": UUID("5e000d61-7caa-435a-b4c1-2f0e8a3d6b9a"),
        "status": "queued",
        "received_at": datetime(2026, 12, 20, 10, 0, 0, 123456, tzinfo=UTC),
        "status_changed_at": datetime(2026, 12, 20, 10, 0, 1, tzinfo=UTC),
        "attempts": 0,
        "outcomes": None,
        "errors": {"identity": [], "sensor": [], "location": [], "processing": []},
        "warnings": [],
        "sensor": None,
        "location": None,
        "metadata": {"probe_temperature": None, "shipment_id": None, "public_shipment_id": None},
        "conflicts": [],
    }
    return {**body, **overrides}


def test_ids_and_times_serialize_to_the_same_strings_as_before():
    text = exact_dumps(models.IngestionStatusResponse(**pending_body()).model_dump())
    assert text == (
        '{"ingest_event_id": "5e000d61-7caa-435a-b4c1-2f0e8a3d6b9a", "status": "queued", '
        '"received_at": "2026-12-20T10:00:00.123456Z", '
        '"status_changed_at": "2026-12-20T10:00:01Z", "attempts": 0, "outcomes": null, '
        '"errors": {"identity": [], "sensor": [], "location": [], "processing": []}, '
        '"warnings": [], "sensor": null, "location": null, '
        '"metadata": {"probe_temperature": null, "shipment_id": null, '
        '"public_shipment_id": null}, "conflicts": []}'
    )


def test_decimals_inside_issues_and_records_are_written_exactly():
    issue = {"code": "c", "field": "f", "message": "m", "raw": Decimal("95.0")}
    sensor = SensorRecord(
        device_id="A",
        device_imei="357937071562104",
        timestamp=0,
        provider="Tive",
        type="Active",
        temperature=Decimal("10.50"),
        humidity=None,
        light_level=None,
        accelerometer=None,
        tilt=None,
        box_open=None,
    )
    body = models.IngestionStatusResponse(
        **pending_body(warnings=[issue], sensor=sensor, status="processed")
    )
    text = exact_dumps(body.model_dump())
    assert '"raw": 95.0' in text
    assert '"temperature": 10.50' in text


def test_a_stored_whole_number_becomes_a_decimal_again_only_where_the_model_says_so():
    # Postgres jsonb returns Decimal("40") as 40, which the strict px models refuse.
    stored = {"latitude": 40, "battery_level": 65, "address": None, "altitude": None}
    fixed = models.exact_numbers(stored, LocationRecord)
    assert fixed["latitude"] == Decimal(40) and type(fixed["latitude"]) is Decimal
    assert type(fixed["battery_level"]) is int  # an int field stays an int


def test_unknown_fields_are_refused():
    with pytest.raises(ValueError, match="extra"):
        models.HealthResponse(status="ok", database="ok", extra=1)
