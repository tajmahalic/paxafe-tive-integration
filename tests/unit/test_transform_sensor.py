"""Sensor part: core vs optional fields, nulls, coercion, probe faults (ADR-013/015/026)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.transform import transform
from tests.unit.transform_helpers import DELETE, canon, codes, schema_errors, with_fields

D = Decimal


def run(**changes):
    return transform(with_fields(**changes))


# --- temperature: the core sensor field ------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"Temperature": DELETE}, ("missing", "Temperature")),
        ({"Temperature": None}, ("missing", "Temperature")),
        ({"Temperature": D("10.5")}, ("invalid_type", "Temperature")),
        ({"Temperature": [D("10.5")]}, ("invalid_type", "Temperature")),
        ({"Temperature__Celsius": DELETE}, ("missing", "Temperature.Celsius")),
        ({"Temperature__Celsius": "abc"}, ("invalid_number", "Temperature.Celsius")),
        ({"Temperature__Celsius": "10.5C"}, ("invalid_number", "Temperature.Celsius")),
        ({"Temperature__Celsius": ""}, ("invalid_number", "Temperature.Celsius")),
        ({"Temperature__Celsius": "1e2"}, ("invalid_number", "Temperature.Celsius")),
        ({"Temperature__Celsius": True}, ("invalid_type", "Temperature.Celsius")),
        ({"Temperature__Celsius": {"v": 1}}, ("invalid_type", "Temperature.Celsius")),
        ({"Temperature__Celsius": float("nan")}, ("not_finite", "Temperature.Celsius")),
        ({"Temperature__Celsius": float("inf")}, ("not_finite", "Temperature.Celsius")),
        ({"Temperature__Celsius": D("NaN")}, ("not_finite", "Temperature.Celsius")),
        ({"Temperature__Celsius": D("-Infinity")}, ("not_finite", "Temperature.Celsius")),
        ({"Temperature__Celsius": D("1E+400")}, ("out_of_range", "Temperature.Celsius")),
    ],
)
def test_bad_temperature_invalidates_only_the_sensor(changes, error):
    result = run(**changes)
    assert result.sensor is None
    assert codes(result.sensor_errors) == [error]
    assert result.location is not None  # partial acceptance (ADR-010)
    assert result.location_errors == ()


def test_null_celsius_is_a_valid_null_reading():
    result = run(Temperature__Celsius=None)
    assert result.sensor.model_dump()["temperature"] is None
    assert result.sensor_errors == () and result.warnings == ()
    assert schema_errors(result.sensor.model_dump(), "px-sensor-schema.json") == []


@pytest.mark.parametrize(
    ("raw", "expected", "warned"),
    [
        ("10.5", "10.50", True),
        ("-100", "-100.00", True),
        (D("2.675"), "2.68", False),
        (10, "10.00", False),
        (0, "0.00", False),
        (D("-0.001"), "0.00", False),  # rounds to zero; never "-0.00"
        (2.675, "2.68", False),  # a Python float is read via its shortest repr
    ],
)
def test_temperature_values(raw, expected, warned):
    result = run(Temperature__Celsius=raw)
    assert canon(result.sensor.model_dump()["temperature"]) == canon(D(expected))
    assert codes(result.warnings) == (
        [("numeric_string_coerced", "Temperature.Celsius")] if warned else []
    )


def test_fahrenheit_is_ignored_even_when_malformed():
    result = run(Temperature__Fahrenheit="hot", ProbeTemperature__Fahrenheit=None)
    assert result.sensor is not None and result.warnings == ()


# --- optional fields: null the field, keep the part (ADR-026) ---------------------------


@pytest.mark.parametrize(
    ("changes", "field", "expected", "warning"),
    [
        ({"Humidity__Percentage": D("100")}, "humidity", "100.0", None),
        ({"Humidity__Percentage": D("0")}, "humidity", "0.0", None),
        ({"Humidity__Percentage": D("100.1")}, "humidity", None, "out_of_range"),
        ({"Humidity__Percentage": D("100.04")}, "humidity", None, "out_of_range"),  # raw checked
        ({"Humidity__Percentage": D("-0.1")}, "humidity", None, "out_of_range"),
        ({"Humidity__Percentage": "wet"}, "humidity", None, "invalid_number"),
        ({"Humidity__Percentage": None}, "humidity", None, None),
        ({"Humidity": None}, "humidity", None, None),
        ({"Humidity": DELETE}, "humidity", None, None),
        ({"Humidity": {}}, "humidity", None, None),
        ({"Humidity": "38.7"}, "humidity", None, "invalid_type"),
        ({"Light__Lux": 0}, "light_level", "0.0", None),
        ({"Light__Lux": D("0.04")}, "light_level", "0.0", None),
        ({"Light__Lux": D("0.05")}, "light_level", "0.1", None),
        ({"Light__Lux": D("-1")}, "light_level", None, "out_of_range"),
        ({"Light__Lux": False}, "light_level", None, "invalid_type"),  # false is not 0
        ({"Light__Lux": D("1E+40")}, "light_level", None, "out_of_range"),
    ],
)
def test_optional_sensor_fields(changes, field, expected, warning):
    result = run(**changes)
    assert result.sensor_errors == ()
    value = result.sensor.model_dump()[field]
    assert canon(value) == canon(None if expected is None else D(expected))
    assert [code for code, _ in codes(result.warnings)] == ([warning] if warning else [])
    if warning:
        assert "set to null" in result.warnings[0].message
    assert schema_errors(result.sensor.model_dump(), "px-sensor-schema.json") == []


def test_zero_light_is_zero_not_null():
    assert run(Light__Lux=0).sensor.model_dump()["light_level"] == D("0.0")
    assert run(Light__Lux=None).sensor.model_dump()["light_level"] is None


def test_accelerometer_mapping_and_rounding():
    accel = run(
        Accelerometer={"G": D("0.9995"), "X": D("-0.0005"), "Y": 0, "Z": D("1.001")}
    ).sensor.model_dump()["accelerometer"]
    assert canon(accel) == canon(
        {"x": D("-0.001"), "y": D("0.000"), "z": D("1.001"), "magnitude": D("1.000")}
    )


def test_accelerometer_missing_axes_and_bad_values():
    result = run(Accelerometer={"X": "fast", "Y": None, "G": D("1.5")})
    assert canon(result.sensor.model_dump()["accelerometer"]) == canon(
        {"x": None, "y": None, "z": None, "magnitude": D("1.500")}
    )
    assert codes(result.warnings) == [("invalid_number", "Accelerometer.X")]


@pytest.mark.parametrize("value", [None, DELETE])
def test_absent_accelerometer_is_null(value):
    assert run(Accelerometer=value).sensor.model_dump()["accelerometer"] is None


def test_non_object_accelerometer_is_null_with_warning():
    result = run(Accelerometer=[1, 2, 3])
    assert result.sensor.model_dump()["accelerometer"] is None
    assert codes(result.warnings) == [("invalid_type", "Accelerometer")]


def test_tilt_and_box_open_are_always_null():
    record = run(tilt={"x": 1}, box_open=True).sensor.model_dump()  # unknown keys are ignored
    assert record["tilt"] is None and record["box_open"] is None


# --- probe temperature (ADR-015) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected", "warning"),
    [
        (D("327.67"), None, "probe_fault_code"),
        (D("327.670"), None, "probe_fault_code"),
        (-32768, None, "probe_fault_code"),
        (D("-32768.0"), None, "probe_fault_code"),
        ("327.67", None, "probe_fault_code"),  # coerced, then recognised
        (D("327.66"), "327.66", None),
        (D("327.674"), "327.67", None),  # rounds to 327.67 but was a real value
        (D("-32767"), "-32767.00", None),
        (D("9.9375"), "9.94", None),
        (None, None, None),
        ("cold", None, "invalid_number"),
    ],
)
def test_probe_temperature(raw, expected, warning):
    result = run(ProbeTemperature__Celsius=raw)
    assert canon(result.probe_temperature) == canon(expected and D(expected))
    got = [code for code, _ in codes(result.warnings) if code != "numeric_string_coerced"]
    assert got == ([warning] if warning else [])
    assert result.sensor.model_dump()["temperature"] == D("10.08")  # main reading unaffected


@pytest.mark.parametrize("value", [None, DELETE, {}])
def test_absent_probe_is_null_without_warning(value):
    result = run(ProbeTemperature=value)
    assert result.probe_temperature is None and result.warnings == ()


def test_probe_is_not_part_of_the_px_record():
    record = run().sensor.model_dump()
    assert "probe_temperature" not in record
    assert set(record) == {
        "device_id",
        "device_imei",
        "timestamp",
        "provider",
        "type",
        "temperature",
        "humidity",
        "light_level",
        "accelerometer",
        "tilt",
        "box_open",
    }


def test_probe_is_none_when_the_sensor_record_is_invalid():
    """The probe column belongs with the sensor record: no record, no probe value."""
    result = run(Temperature={"Fahrenheit": 50})  # Celsius key missing
    assert result.sensor is None and result.probe_temperature is None
    assert run().probe_temperature is not None  # sample #1 does have one
