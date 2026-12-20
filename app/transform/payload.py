"""The incoming Tive webhook payload as pydantic models (tive-incoming-schema.json).

Attribute names are Tive's own (`DeviceId`, `Location.Latitude`), so the model reads
like the payload. Fields we don't map are ignored here and stay in the stored raw
payload. Validating a payload reads and normalizes every field we use:

    tive = TivePayload.model_validate(payload, context=ReadContext())

A plain pydantic model accepts or rejects a payload as a whole. Our rules need finer
outcomes, so each field is declared with one of four policies (ADR-010, ADR-026):

| Policy              | Used for                       | A bad value means                      |
|---------------------|--------------------------------|----------------------------------------|
| identity field      | DeviceId, DeviceName, epoch    | validation fails: message rejected     |
| `part(...)`         | Temperature, Location sections | that part is invalid (error recorded)  |
| `Core*`             | Celsius, Latitude, Longitude   | error inside its part's section        |
| `Opt*`, `Section`   | everything else                | field becomes None, warning recorded   |

Part errors and warnings are collected in the ReadContext passed to model_validate.
So validation only *fails* for identity problems; everything else is recorded and
the model is still built.

Values are kept as sent: numbers become exact Decimals (not rounded here; the PAXAFE
records round them), and ranges are pydantic Field(ge=, le=) constraints checked on
that exact value. Two things are normalized while reading: epoch seconds become
milliseconds (ADR-012), and clean numeric strings are accepted with a warning (ADR-013).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, TypeVar

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    WrapValidator,
)
from pydantic_core import PydanticCustomError

from app.transform import rules
from app.transform.result import Issue
from app.transform.rounding import can_round

# --- where findings go -------------------------------------------------------------


@dataclass
class ReadContext:
    """Collects what validation finds without failing it. Pass a fresh one each time."""

    identity_warnings: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)  # sensor and location fields
    errors: dict[str, list[Issue]] = field(default_factory=lambda: {"sensor": [], "location": []})
    sections: list[str] = field(default_factory=list)  # e.g. ["Location", "Accuracy"]


def _ctx(info: ValidationInfo) -> ReadContext:
    if not isinstance(info.context, ReadContext):
        raise TypeError("validate with context=ReadContext()")
    return info.context


def problem(code: str, message: str) -> PydanticCustomError:
    """A validation error with our own code. Braces are escaped: pydantic formats them."""
    return PydanticCustomError(code, message.replace("{", "{{").replace("}", "}}"))


def issues_from(exc: ValidationError, prefix: str = "") -> list[Issue]:
    """Turn pydantic's errors into our Issues, with dotted Tive field paths."""
    found = []
    for error in exc.errors():
        path = ".".join([prefix, *map(str, error["loc"])] if prefix else map(str, error["loc"]))
        if error["type"] == "missing":  # pydantic's own: the key is absent
            found.append(Issue("missing", path, f"{path} is required"))
        else:
            found.append(Issue(error["type"], path, error["msg"], copy.deepcopy(error["input"])))
    return found


_BOUND_MESSAGES = {
    "greater_than_equal": ("ge", "below the minimum"),
    "less_than_equal": ("le", "above the maximum"),
}


def _bound_problem(exc: ValidationError) -> PydanticCustomError:
    """A Field(ge=, le=) violation, reported with our own code (out_of_range)."""
    error = exc.errors()[0]
    if error["type"] in _BOUND_MESSAGES:
        key, words = _BOUND_MESSAGES[error["type"]]
        return problem("out_of_range", f"{error['input']} is {words} {error['ctx'][key]}")
    return problem(error["type"], error["msg"])


def _type_name(raw: Any) -> str:
    return "null" if raw is None else type(raw).__name__


# --- converters: raw JSON value -> clean value, or raise a problem ------------------

_CLEAN_DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?")  # ADR-013: "10.5", "-100"
_CLEAN_INTEGER = re.compile(r"-?[0-9]+")

Convert = Callable[[Any, str, ReadContext], Any]


def to_decimal(raw: Any, path: str, ctx: ReadContext) -> Decimal:
    """A finite number. A clean numeric string is converted with a warning (ADR-013)."""
    if isinstance(raw, bool):  # bool is a subclass of int in Python
        raise problem("invalid_type", "expected a number, got a boolean")
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, Decimal | float):
        value = raw if isinstance(raw, Decimal) else Decimal(repr(raw))
        if not value.is_finite():
            raise problem("not_finite", f"expected a finite number, got {raw}")
        return value
    if isinstance(raw, str):
        if not _CLEAN_DECIMAL.fullmatch(raw):
            raise problem("invalid_number", f"{raw!r} is not a number")
        ctx.warnings.append(
            Issue("numeric_string_coerced", path, f"numeric string {raw!r} read as a number", raw)
        )
        return Decimal(raw)
    raise problem("invalid_type", f"expected a number, got {_type_name(raw)}")


def to_integer(raw: Any, path: str, ctx: ReadContext) -> int:
    """A JSON integer. A clean integer string is converted with a warning (ADR-013).
    Fractions (65.5) and integral decimals (65.0) are refused: the Tive schema says integer."""
    if isinstance(raw, bool):
        raise problem("invalid_type", "expected an integer, got a boolean")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _CLEAN_INTEGER.fullmatch(raw):
        try:
            value = int(raw)
        except ValueError:  # Python refuses integer strings over 4,300 digits
            raise problem(
                "out_of_range", f"integer string of {len(raw)} digits is too long"
            ) from None
        ctx.warnings.append(
            Issue("numeric_string_coerced", path, f"numeric string {raw!r} read as an integer", raw)
        )
        return value
    raise problem("invalid_type", f"expected an integer, got {_type_name(raw)} {raw!r}")


def to_string(raw: Any, path: str, ctx: ReadContext) -> str:
    if not isinstance(raw, str):
        raise problem("invalid_type", f"expected a string, got {_type_name(raw)}")
    return raw


def decimal(places: int | None = None) -> Convert:
    """An exact Decimal, as sent. Ranges are Field(ge=, le=) constraints on the field.
    `places` is the precision the PAXAFE record will round to: checked here so that
    rounding later cannot fail on an absurdly large number."""

    def convert(raw: Any, path: str, ctx: ReadContext) -> Decimal:
        value = to_decimal(raw, path, ctx)
        if places is not None and not can_round(value, places):
            raise problem("out_of_range", f"{value} is too large")
        return value

    return convert


def _probe_celsius(raw: Any, path: str, ctx: ReadContext) -> Decimal:
    value = decimal(rules.PROBE_PLACES)(raw, path, ctx)
    if value in rules.PROBE_FAULT_CODES:  # ADR-015, compared exactly, as sent
        raise problem("probe_fault_code", f"probe fault code {raw} means no reading")
    return value


def _location_method(raw: Any, path: str, ctx: ReadContext) -> str:
    method = to_string(raw, path, ctx)
    if method not in rules.LOCATION_SOURCES:  # case-sensitive: the Tive enum is lower case
        raise problem("unknown_value", f"unknown LocationMethod {method!r}")
    return method


# --- field policies ------------------------------------------------------------------
# A field's dotted path ("Location.Accuracy.Meters") is worked out while reading: each
# section pushes its name while its fields are validated. Nothing is spelt out twice.


def _path(info: ValidationInfo) -> str:
    return ".".join([*_ctx(info).sections, str(info.field_name)])


def _inside(info: ValidationInfo, handler: Callable[[Any], Any], raw: Any) -> Any:
    """Validate a section's fields with the section's name on the path."""
    sections = _ctx(info).sections
    sections.append(str(info.field_name))
    try:
        return handler(raw)
    finally:
        sections.pop()


def _converted(
    raw: Any, convert: Convert, handler: Callable[[Any], Any], info: ValidationInfo
) -> Any:
    """Convert the raw value, then let pydantic check the field's Field(ge=, le=) bounds
    on the exact result. Any problem is raised with our own code."""
    value = convert(raw, _path(info), _ctx(info))
    try:
        return handler(value)
    except ValidationError as exc:
        raise _bound_problem(exc) from None


def core(convert: Convert, nullable: bool = False) -> WrapValidator:
    """A field its part can't do without: a bad value is an error in that part."""

    def validate(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
        if raw is None:
            if nullable:
                return None
            raise problem("missing", f"{_path(info)} is required")
        return _converted(raw, convert, handler, info)

    return WrapValidator(validate)


def optional(convert: Convert) -> WrapValidator:
    """Null or missing gives None silently; a bad value gives None plus a warning."""

    def validate(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
        if raw is None:
            return None
        try:
            return _converted(raw, convert, handler, info)
        except PydanticCustomError as exc:
            _ctx(info).warnings.append(
                Issue(exc.type, _path(info), exc.message() + "; set to null", copy.deepcopy(raw))
            )
            return None

    return WrapValidator(validate)


def _optional_section(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
    """An optional nested object (Humidity, Battery, ...). A non-object is ignored with a
    warning, and every field inside it is then None. Its fields are all optional, so
    validating it never fails."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        _ctx(info).warnings.append(
            Issue(
                "invalid_type",
                _path(info),
                f"expected an object, got {_type_name(raw)}; set to null",
                copy.deepcopy(raw),
            )
        )
        return None
    return _inside(info, handler, raw)


def part(name: str) -> WrapValidator:
    """The section a part depends on (Temperature for sensor, Location for location).
    Any problem in it is recorded as an error of that part, and the field becomes None;
    the other part and the rest of the payload are unaffected."""

    def validate(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
        errors, path = _ctx(info).errors[name], _path(info)
        if raw is None:
            errors.append(Issue("missing", path, f"{path} is required"))
            return None
        if not isinstance(raw, dict):
            errors.append(
                Issue(
                    "invalid_type",
                    path,
                    f"expected an object, got {_type_name(raw)}",
                    copy.deepcopy(raw),
                )
            )
            return None
        try:
            return _inside(info, handler, raw)
        except ValidationError as exc:
            errors.extend(issues_from(exc, prefix=path))
            return None

    return WrapValidator(validate)


# --- identity (any problem rejects the message, ADR-010) ----------------------------

_IMEI = re.compile(rules.IMEI_PATTERN)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _device_id(raw: Any) -> str:
    if raw is None:
        raise problem("missing", "DeviceId is required")
    if not isinstance(raw, str):
        # A JSON number would lose leading zeros and isn't what the schema allows.
        raise problem("invalid_type", "DeviceId must be a string")
    if not _IMEI.fullmatch(raw):
        raise problem("invalid_format", "DeviceId must be exactly 15 digits")
    return raw


def _device_name(raw: Any) -> str:
    if raw is None:
        raise problem("missing", "DeviceName is required")
    if not isinstance(raw, str):
        raise problem("invalid_type", "DeviceName must be a string")
    if not raw.strip():
        raise problem("empty", "DeviceName must not be blank")
    return raw  # kept exactly as sent


def _epoch_ms(raw: Any, info: ValidationInfo) -> int:
    if raw is None:
        raise problem("missing", "EntryTimeEpoch is required")
    # Strict on purpose: this is part of the natural key, so no string or float guessing.
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise problem("invalid_type", "EntryTimeEpoch must be an integer")
    if raw < 0:
        raise problem("out_of_range", "EntryTimeEpoch is negative")
    ms = raw
    if raw < rules.EPOCH_SECONDS_BELOW:  # ADR-012 (assumption)
        ms = raw * 1000
        _ctx(info).identity_warnings.append(
            Issue(
                "epoch_seconds_converted",
                "EntryTimeEpoch",
                f"{raw} looks like epoch seconds; multiplied by 1000 to {ms} ms",
                raw,
            )
        )
    if ms > rules.MAX_TIMESTAMP_MS:
        raise problem("out_of_range", "EntryTimeEpoch exceeds int64 ms")
    return ms


def _account_id(raw: Any) -> int | None:
    if raw is None:
        return None  # absent: the API key's account is used (ADR-018)
    if isinstance(raw, bool) or not isinstance(raw, int):
        # Refuse rather than ignore: ignoring "999" would skip the account check.
        raise problem("invalid_type", "AccountId must be an integer")
    return raw


def _entry_time_utc(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
    """Informational only: compared with EntryTimeEpoch, which always wins (ADR-012).
    Never fails; a problem is a warning. Skipped when EntryTimeEpoch itself is bad."""
    epoch_ms = info.data.get("EntryTimeEpoch")
    if raw is None or epoch_ms is None:
        return raw if isinstance(raw, str) else None
    try:
        if not isinstance(raw, str):
            raise ValueError("not a string")
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            raise ValueError("no time zone")
    except ValueError as exc:
        _ctx(info).identity_warnings.append(
            Issue("utc_unparseable", "EntryTimeUtc", f"cannot read EntryTimeUtc ({exc})", raw)
        )
        return None
    diff_ms = (parsed - _EPOCH) // timedelta(milliseconds=1) - epoch_ms
    if abs(diff_ms) > rules.UTC_TOLERANCE_MS:
        _ctx(info).identity_warnings.append(
            Issue(
                "utc_mismatch",
                "EntryTimeUtc",
                f"EntryTimeUtc differs from EntryTimeEpoch by {diff_ms / 3_600_000:+.4g} h "
                f"({diff_ms:+d} ms); EntryTimeEpoch used",
                raw,
            )
        )
    return raw


# --- field types: what a value becomes, and what a bad one means -----------------------
# Values are kept exactly as sent; the PAXAFE records round them (sensor.py, location.py).
# Bounds are pydantic Field constraints, checked on the exact value (humidity 100.04 is
# out of range even though it would round to 100.0).
#
# Core: a bad value is an error that invalidates the part.
CoreCelsius = Annotated[Decimal | None, core(decimal(rules.TEMPERATURE_PLACES), nullable=True)]
CoreLatitude = Annotated[
    Decimal, Field(ge=rules.LATITUDE_RANGE[0], le=rules.LATITUDE_RANGE[1]), core(decimal())
]
CoreLongitude = Annotated[
    Decimal, Field(ge=rules.LONGITUDE_RANGE[0], le=rules.LONGITUDE_RANGE[1]), core(decimal())
]
# Optional: a bad value becomes None, with a warning.
OptHumidity = Annotated[
    Decimal | None,
    Field(ge=rules.HUMIDITY_RANGE[0], le=rules.HUMIDITY_RANGE[1]),
    optional(decimal(rules.HUMIDITY_PLACES)),
]
OptLux = Annotated[Decimal | None, Field(ge=rules.LIGHT_MIN), optional(decimal(rules.LIGHT_PLACES))]
# No accelerometer range: the Tive schema only *describes* X/Y/Z as -1..1, and sample #6
# has Z = 1.001. G has no documented range.
OptAccel = Annotated[Decimal | None, optional(decimal(rules.ACCELEROMETER_PLACES))]
OptProbe = Annotated[Decimal | None, optional(_probe_celsius)]
OptMetres = Annotated[Decimal | None, Field(ge=0), optional(decimal(0))]
OptLocationMethod = Annotated[str | None, optional(_location_method)]
OptText = Annotated[str | None, optional(to_string)]
OptCount = Annotated[int | None, Field(ge=0), optional(to_integer)]
OptBattery = Annotated[
    int | None,
    Field(ge=rules.BATTERY_RANGE[0], le=rules.BATTERY_RANGE[1]),
    optional(to_integer),
]
OptDbm = Annotated[
    Decimal | None,
    Field(ge=rules.DBM_RANGE[0], le=rules.DBM_RANGE[1]),
    optional(decimal(rules.CELLULAR_DBM_PLACES)),
]

# A nested object: Section[HumidityIn]. Optional; a non-object becomes None with a warning.
_T = TypeVar("_T")
Section = Annotated[_T | None, WrapValidator(_optional_section)]
REQUIRED_PART: Any = Field(None, validate_default=True)  # a missing key reaches part()


# --- the models ----------------------------------------------------------------------


class TiveModel(BaseModel):
    # strict: after our converters, values must already have the declared type.
    # extra="ignore": unmapped Tive fields stay in the raw payload only.
    model_config = ConfigDict(strict=True, frozen=True, extra="ignore")


class TemperatureIn(TiveModel):
    # The key is required; null is a valid "no reading". Fahrenheit is ignored (ADR-008).
    Celsius: CoreCelsius


class HumidityIn(TiveModel):
    Percentage: OptHumidity = None


class LightIn(TiveModel):
    Lux: OptLux = None


class AccelerometerIn(TiveModel):
    X: OptAccel = None
    Y: OptAccel = None
    Z: OptAccel = None
    G: OptAccel = None


class ProbeTemperatureIn(TiveModel):
    Celsius: OptProbe = None


class AccuracyIn(TiveModel):
    # Meters only: Kilometers/Miles are not converted when Meters is missing (ADR-027).
    Meters: OptMetres = None


class LocationIn(TiveModel):
    Latitude: CoreLatitude
    Longitude: CoreLongitude
    Accuracy: Section[AccuracyIn] = None
    LocationMethod: OptLocationMethod = None
    FormattedAddress: OptText = None
    WifiAccessPointUsedCount: OptCount = None


class BatteryIn(TiveModel):
    Percentage: OptBattery = None


class CellularIn(TiveModel):
    Dbm: OptDbm = None


class TivePayload(TiveModel):
    """One Tive webhook payload, read and normalized. Field order is validation order,
    which is also the order of errors and warnings."""

    # Identity: any problem rejects the message.
    DeviceId: Annotated[str, BeforeValidator(_device_id)]  # the IMEI -> device_imei
    DeviceName: Annotated[str, BeforeValidator(_device_name)]  # -> device_id
    EntryTimeEpoch: Annotated[int, BeforeValidator(_epoch_ms)]  # normalized to ms
    AccountId: Annotated[int | None, BeforeValidator(_account_id)] = None
    EntryTimeUtc: Annotated[str | None, WrapValidator(_entry_time_utc)] = None
    # Sensor part
    Temperature: Annotated[TemperatureIn | None, part("sensor")] = REQUIRED_PART
    Humidity: Section[HumidityIn] = None
    Light: Section[LightIn] = None
    Accelerometer: Section[AccelerometerIn] = None
    ProbeTemperature: Section[ProbeTemperatureIn] = None
    # Location part
    Location: Annotated[LocationIn | None, part("location")] = REQUIRED_PART
    Battery: Section[BatteryIn] = None
    Cellular: Section[CellularIn] = None
    # Ours, stored beside the location record
    ShipmentId: OptText = None
    PublicShipmentId: OptText = None
