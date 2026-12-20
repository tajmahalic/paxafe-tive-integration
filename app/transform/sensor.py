"""Tive payload -> PAXAFE sensor record (px-sensor-schema.json).

| PAXAFE field    | Tive source               | Rule                                        |
|-----------------|---------------------------|---------------------------------------------|
| temperature     | Temperature.Celsius       | core field; 2 dp; null allowed              |
| humidity        | Humidity.Percentage       | 1 dp; 0-100 else null + warning             |
| light_level     | Light.Lux                 | 1 dp; >= 0 else null + warning              |
| accelerometer   | Accelerometer.X/Y/Z/G     | 3 dp each; G -> magnitude; null if absent   |
| tilt, box_open  | (not provided by Tive)    | null                                        |
| (ours) probe    | ProbeTemperature.Celsius  | 2 dp; fault codes -> null + warning         |

Fahrenheit values are ignored: PAXAFE stores Celsius only.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.transform import rules
from app.transform.fields import (
    FieldProblem,
    check_range,
    child,
    optional,
    optional_object,
    read_decimal,
    read_object,
    read_rounded,
    round_value,
)
from app.transform.models import Accelerometer, SensorRecord
from app.transform.result import Identity, Issue, SensorPart


def _temperature(
    payload: dict[str, Any], errors: list[Issue], warnings: list[Issue]
) -> Decimal | None:
    """The rounded Celsius value, or None. None is a valid reading unless `errors` grew."""
    if "Temperature" not in payload or payload["Temperature"] is None:
        errors.append(Issue("missing", "Temperature", "Temperature is required"))
        return None
    try:
        temperature = read_object(payload["Temperature"])
    except FieldProblem as problem:
        errors.append(problem.issue("Temperature"))
        return None
    if "Celsius" not in temperature:
        errors.append(Issue("missing", "Temperature.Celsius", "Temperature.Celsius is required"))
        return None
    raw = temperature["Celsius"]
    if raw is None:
        return None  # Tive and PAXAFE both allow a null temperature
    try:
        return read_rounded(raw, "Temperature.Celsius", warnings, rules.TEMPERATURE_PLACES)
    except FieldProblem as problem:
        errors.append(problem.issue("Temperature.Celsius"))
        return None


def _bounded(
    field: str, raw: Any, places: int, low: Any, high: Any, warnings: list[Issue]
) -> Decimal | None:
    def read(value: Any) -> Decimal:
        # The range is checked on the value as sent (the Tive schema's limits), so
        # humidity 100.04 is out of range even though it would round to 100.0.
        exact = read_decimal(value, field, warnings)
        check_range(exact, low, high, value)
        return round_value(exact, places, value)

    return optional(field, raw, read, warnings)


def _accelerometer(payload: dict[str, Any], warnings: list[Issue]) -> Accelerometer | None:
    accel = optional_object("Accelerometer", payload.get("Accelerometer"), warnings)
    if accel is None:
        return None

    def axis(key: str) -> Decimal | None:
        field = f"Accelerometer.{key}"
        return optional(
            field,
            accel.get(key),
            lambda v: read_rounded(v, field, warnings, rules.ACCELEROMETER_PLACES),
            warnings,
        )

    # No range check: the Tive schema only *describes* X/Y/Z as -1..1, and sample #6
    # has Z = 1.001. G has no documented range.
    return Accelerometer(x=axis("X"), y=axis("Y"), z=axis("Z"), magnitude=axis("G"))


def _probe(payload: dict[str, Any], warnings: list[Issue]) -> Decimal | None:
    probe = optional_object("ProbeTemperature", payload.get("ProbeTemperature"), warnings)
    field = "ProbeTemperature.Celsius"

    def read(raw: Any) -> Decimal:
        exact = read_decimal(raw, field, warnings)
        if exact in rules.PROBE_FAULT_CODES:  # compared exactly, before rounding
            raise FieldProblem("probe_fault_code", f"probe fault code {raw} means no reading", raw)
        return round_value(exact, rules.PROBE_PLACES, raw)

    return optional(field, child(probe, "Celsius"), read, warnings)


def build_sensor(
    payload: dict[str, Any], identity: Identity, warnings: list[Issue]
) -> tuple[SensorPart | None, list[Issue]]:
    errors: list[Issue] = []
    temperature = _temperature(payload, errors, warnings)
    humidity = optional_object("Humidity", payload.get("Humidity"), warnings)
    light = optional_object("Light", payload.get("Light"), warnings)
    humidity_value = _bounded(
        "Humidity.Percentage",
        child(humidity, "Percentage"),
        rules.HUMIDITY_PLACES,
        *rules.HUMIDITY_RANGE,
        warnings,
    )
    light_value = _bounded(
        "Light.Lux", child(light, "Lux"), rules.LIGHT_PLACES, rules.LIGHT_MIN, None, warnings
    )
    accelerometer = _accelerometer(payload, warnings)
    probe = _probe(payload, warnings)
    if errors:
        return None, errors
    record = SensorRecord(
        device_id=identity.device_id,
        device_imei=identity.device_imei,
        timestamp=identity.timestamp_ms,
        provider=rules.PROVIDER,
        type=rules.DEVICE_TYPE,
        temperature=temperature,
        humidity=humidity_value,
        light_level=light_value,
        accelerometer=accelerometer,
        tilt=None,
        box_open=None,
    )
    return SensorPart(record=record, probe_temperature=probe), errors
