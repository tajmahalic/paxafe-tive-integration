"""The pydantic output models must match the supplied px JSON Schemas.

The schemas are the authority (PAXAFE wrote them); the models are our Python copy. Both
are reduced to the same plain description (field -> types, allowed values, bounds,
nested fields) and compared, so a field added, removed, renamed, made nullable or
re-bounded on one side only fails here.
"""

from __future__ import annotations

import json
import types
from decimal import Decimal
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import pytest
from annotated_types import Ge, Le
from pydantic import BaseModel, ValidationError

from app.transform import transform
from app.transform.models import Accelerometer, Address, LocationRecord, SensorRecord
from tests.unit.transform_helpers import FIXTURES, D, sample, schema_errors

SENSOR_SCHEMA = "px-sensor-schema.json"
LOCATION_SCHEMA = "px-location-schema.json"

PY_TO_JSON = {Decimal: "number", int: "integer", str: "string", bool: "boolean"}


def describe_schema(properties: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for name, prop in properties.items():
        kinds = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
        enum = prop.get("enum")
        out[name] = {
            "types": set(kinds),
            "enum": None if enum is None else {v for v in enum if v is not None},
            "min": prop.get("minimum"),
            "max": prop.get("maximum"),
            "fields": describe_schema(prop["properties"]) if "properties" in prop else None,
        }
    return out


def describe_model(model: type[BaseModel]) -> dict[str, Any]:
    out = {}
    for name, info in model.model_fields.items():
        annotation = info.annotation
        members = (
            get_args(annotation)
            if get_origin(annotation) in (Union, types.UnionType)
            else (annotation,)
        )
        kinds, enum, nested = set(), None, None
        for member in members:
            if get_origin(member) is Annotated:
                member = get_args(member)[0]  # Number = Annotated[Decimal, serializer]
            if member is type(None):
                kinds.add("null")
            elif get_origin(member) is Literal:
                kinds.add("string")
                enum = set(get_args(member))
            elif isinstance(member, type) and issubclass(member, BaseModel):
                kinds.add("object")
                nested = describe_model(member)
            else:
                kinds.add(PY_TO_JSON[member])
        bounds = {type(m): m for m in info.metadata if isinstance(m, Ge | Le)}
        out[name] = {
            "types": kinds,
            "enum": enum,
            "min": bounds[Ge].ge if Ge in bounds else None,
            "max": bounds[Le].le if Le in bounds else None,
            "fields": nested,
        }
    return out


def _schema(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


@pytest.mark.parametrize(
    ("model", "schema"), [(SensorRecord, SENSOR_SCHEMA), (LocationRecord, LOCATION_SCHEMA)]
)
def test_model_matches_its_px_schema(model, schema):
    assert describe_model(model) == describe_schema(_schema(schema)["properties"])


@pytest.mark.parametrize(
    ("model", "schema"), [(SensorRecord, SENSOR_SCHEMA), (LocationRecord, LOCATION_SCHEMA)]
)
def test_every_schema_required_field_is_required_in_the_model(model, schema):
    required = {name for name, info in model.model_fields.items() if info.is_required()}
    assert set(_schema(schema)["required"]) <= required


def test_the_comparison_notices_a_difference():
    """Guard against a comparison that always passes."""
    schema = describe_schema(_schema(LOCATION_SCHEMA)["properties"])
    schema["battery_level"]["max"] = 99
    assert describe_model(LocationRecord) != schema


# --- the models refuse bad records --------------------------------------------------


def _location(**changes: Any) -> dict[str, Any]:
    record = transform(sample(1)).location.record.model_dump()
    record.update(changes)
    return record


def test_a_valid_record_round_trips():
    record = _location()
    assert LocationRecord.model_validate(record).model_dump() == record


@pytest.mark.parametrize(
    "changes",
    [
        {"latitude": D("90.1")},  # out of range
        {"battery_level": 101},
        {"provider": "Acme"},  # not in the schema's enum
        {"location_accuracy_category": "Excellent"},
        {"latitude": "40.8"},  # strict: a string is not a number
        {"battery_level": True},  # strict: a boolean is not an integer
        {"timestamp": -1},
        {"spurious_field": 1},  # extra="forbid"
    ],
)
def test_location_model_rejects(changes):
    with pytest.raises(ValidationError):
        LocationRecord.model_validate(_location(**changes))


def test_missing_field_is_rejected():
    record = _location()
    del record["wifi_access_points"]
    with pytest.raises(ValidationError):
        LocationRecord.model_validate(record)


def test_nested_models_are_strict_too():
    with pytest.raises(ValidationError):
        Accelerometer(x="0.1", y=None, z=None, magnitude=None)
    with pytest.raises(ValidationError):
        Address(
            street=None, locality=None, state=None, country=None, postal_code=None,
            full_address=None, extra="x",
        )  # fmt: skip


# --- JSON output ---------------------------------------------------------------------


@pytest.mark.parametrize("number", [n for n in range(1, 14) if n not in (5, 13)])
def test_model_dump_json_validates_against_the_px_schemas(number):
    result = transform(sample(number))
    for part, schema in ((result.sensor, SENSOR_SCHEMA), (result.location, LOCATION_SCHEMA)):
        if part is not None:
            as_json = json.loads(part.record.model_dump_json())
            assert schema_errors(as_json, schema) == []


def test_model_dump_json_writes_numbers_not_strings():
    sensor = json.loads(transform(sample(1)).sensor.record.model_dump_json())
    assert sensor["temperature"] == 10.08
    assert sensor["accelerometer"]["magnitude"] == 0.99  # Decimal 0.990 as a JSON number
    location = json.loads(transform(sample(1)).location.record.model_dump_json())
    assert location["latitude"] == 40.810562 and location["cellular_dbm"] == -100.0
