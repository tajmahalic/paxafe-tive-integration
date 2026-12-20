"""The pydantic Tive input model (payload.py) against the supplied Tive schema.

Unmapped Tive fields are ignored (extra="ignore"), so a misspelt field name in the model
would silently read as "always missing". These tests fail instead. Behaviour (what each
field's value becomes) is covered by the sensor, location and identity tests.
"""

from __future__ import annotations

import json
from types import UnionType
from typing import Any, Union, get_args, get_origin

import pytest
from pydantic import BaseModel, ValidationError

from app.transform import transform
from app.transform.payload import ReadContext, TivePayload
from tests.unit.transform_helpers import FIXTURES, D, sample, with_fields

TIVE_SCHEMA = json.loads((FIXTURES / "tive-incoming-schema.json").read_text())


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    """The input model inside `SomeIn | None`, if there is one."""
    members = get_args(annotation) if get_origin(annotation) in (Union, UnionType) else ()
    for member in members or (annotation,):
        if isinstance(member, type) and issubclass(member, BaseModel):
            return member
    return None


def _walk(model: type[BaseModel], schema: dict[str, Any], path: str = ""):
    """Yield (path, model, schema) for the model and every nested input model."""
    yield path, model, schema
    for name, info in model.model_fields.items():
        nested = _nested_model(info.annotation)
        if nested is not None:
            yield from _walk(nested, schema["properties"][name], f"{path}{name}.")


def test_every_model_field_exists_in_the_tive_schema():
    for path, model, schema in _walk(TivePayload, TIVE_SCHEMA):
        unknown = set(model.model_fields) - set(schema["properties"])
        assert not unknown, f"{path or 'payload'} has fields not in the Tive schema: {unknown}"


def test_every_field_the_tive_schema_requires_is_read():
    for path, model, schema in _walk(TivePayload, TIVE_SCHEMA):
        missing = set(schema.get("required", [])) - set(model.model_fields)
        assert not missing, f"{path or 'payload'} does not read required fields {missing}"


def test_the_walk_reaches_every_nested_model():
    paths = {path for path, _, _ in _walk(TivePayload, TIVE_SCHEMA)}
    assert paths == {
        "",
        "Temperature.",
        "Humidity.",
        "Light.",
        "Accelerometer.",
        "ProbeTemperature.",
        "Location.",
        "Location.Accuracy.",
        "Battery.",
        "Cellular.",
    }


# --- reading a payload directly ------------------------------------------------------


def test_sample_1_reads_into_the_model():
    ctx = ReadContext()
    tive = TivePayload.model_validate(sample(1), context=ctx)
    assert tive.DeviceId == "863257063350583" and tive.DeviceName == "A571992"
    assert tive.EntryTimeEpoch == 1739215646000  # 2025-02-10T19:27:26Z
    assert str(tive.Temperature.Celsius) == "10.078125"  # exact, as sent: not rounded here
    assert str(tive.Location.Latitude) == "40.810562"  # exact
    assert tive.Location.LocationMethod == "wifi"  # Tive's value; mapped later
    assert tive.Battery.Percentage == 65
    assert ctx.warnings == [] and ctx.errors == {"sensor": [], "location": []}


def test_only_identity_problems_fail_validation():
    ctx = ReadContext()
    bad_parts = with_fields(Location__Latitude=D("95"), Temperature="hot", Battery__Percentage=101)
    tive = TivePayload.model_validate(bad_parts, context=ctx)  # does not raise
    assert tive.Location is None and tive.Temperature is None and tive.Battery.Percentage is None
    assert [i.field for i in ctx.errors["location"]] == ["Location.Latitude"]
    assert [i.field for i in ctx.errors["sensor"]] == ["Temperature"]
    with pytest.raises(ValidationError):
        TivePayload.model_validate(with_fields(DeviceId="123"), context=ReadContext())


def test_the_model_is_frozen():
    tive = TivePayload.model_validate(sample(1), context=ReadContext())
    with pytest.raises(ValidationError):
        tive.DeviceName = "other"


def test_validation_requires_a_read_context():
    with pytest.raises(TypeError, match="ReadContext"):
        TivePayload.model_validate(sample(1))


def test_input_keeps_exact_values_and_the_records_round_them():
    """Rounding is a PAXAFE output concern: TivePayload keeps what Tive sent."""
    tive = TivePayload.model_validate(sample(1), context=ReadContext())
    assert str(tive.Accelerometer.G) == "0.9901862198596787"
    assert tive.Location.Accuracy.Meters == 23 and isinstance(tive.Location.Accuracy.Meters, D)
    result = transform(sample(1))
    assert str(result.sensor.temperature) == "10.08"
    assert str(result.sensor.accelerometer.magnitude) == "0.990"
    assert result.location.location_accuracy == 23


def test_field_bounds_are_checked_on_the_exact_value_with_our_code():
    ctx = ReadContext()
    tive = TivePayload.model_validate(with_fields(Humidity__Percentage=D("100.04")), context=ctx)
    assert tive.Humidity.Percentage is None
    (warning,) = ctx.warnings
    assert (warning.code, warning.field) == ("out_of_range", "Humidity.Percentage")
    assert warning.message == "100.04 is above the maximum 100; set to null"
    assert warning.raw == D("100.04")


@pytest.mark.parametrize(
    ("lux", "accepted"),
    [(D("1E+15"), True), (D("1000000000000000.1"), False), (D("1E+400"), False)],
)
def test_numbers_beyond_the_reading_limit_are_refused(lux, accepted):
    ctx = ReadContext()
    tive = TivePayload.model_validate(with_fields(Light__Lux=lux), context=ctx)
    assert (tive.Light.Lux == lux) is accepted
    if not accepted:
        assert [(w.code, w.field) for w in ctx.warnings] == [("out_of_range", "Light.Lux")]
