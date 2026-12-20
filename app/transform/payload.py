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

Values are normalized as they are read: numbers become exact Decimals, rounded half
away from zero to the px precision; ranges are checked on the value as sent; epoch
seconds become milliseconds (ADR-012); clean numeric strings are accepted with a
warning (ADR-013).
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
from app.transform.rounding import NumberTooLarge, round_half_up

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


def _check_range[T](value: T, low: Any, high: Any) -> T:
    if (low is not None and value < low) or (high is not None and value > high):
        bounds = f"[{'' if low is None else low}, {'' if high is None else high}]"
        raise problem("out_of_range", f"{value} is outside {bounds}")
    return value


def _round(value: Decimal, places: int) -> Decimal:
    try:
        return round_half_up(value, places)
    except NumberTooLarge:
        raise problem("out_of_range", f"{value} is too large") from None


def number(places: int | None = None, low: Any = None, high: Any = None) -> Convert:
    """Decimal, range-checked on the exact value as sent, then rounded to `places`."""

    def convert(raw: Any, path: str, ctx: ReadContext) -> Decimal:
        exact = _check_range(to_decimal(raw, path, ctx), low, high)
        if places is None:
            return exact.copy_abs() if exact.is_zero() else exact  # -0.0 -> 0.0
        return _round(exact, places)

    return convert


def integer(low: Any = None, high: Any = None) -> Convert:
    def convert(raw: Any, path: str, ctx: ReadContext) -> int:
        return _check_range(to_integer(raw, path, ctx), low, high)

    return convert


def _whole_metres(raw: Any, path: str, ctx: ReadContext) -> int:
    exact = _check_range(to_decimal(raw, path, ctx), Decimal(0), None)
    return int(_round(exact, 0))


def _probe_celsius(raw: Any, path: str, ctx: ReadContext) -> Decimal:
    exact = to_decimal(raw, path, ctx)
    if exact in rules.PROBE_FAULT_CODES:  # ADR-015, compared exactly, before rounding
        raise problem("probe_fault_code", f"probe fault code {raw} means no reading")
    return _round(exact, rules.PROBE_PLACES)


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


def core(convert: Convert, nullable: bool = False) -> BeforeValidator:
    """A field its part can't do without: a bad value is an error in that part."""

    def validate(raw: Any, info: ValidationInfo) -> Any:
        path = _path(info)
        if raw is None:
            if nullable:
                return None
            raise problem("missing", f"{path} is required")
        return convert(raw, path, _ctx(info))

    return BeforeValidator(validate)


def optional(convert: Convert) -> WrapValidator:
    """Null or missing gives None silently; a bad value gives None plus a warning."""

    def validate(raw: Any, handler: Callable[[Any], Any], info: ValidationInfo) -> Any:
        if raw is None:
            return None
        ctx, path = _ctx(info), _path(info)
        try:
            value = convert(raw, path, ctx)
        except PydanticCustomError as exc:
            ctx.warnings.append(
                Issue(exc.type, path, exc.message() + "; set to null", copy.deepcopy(raw))
            )
            return None
        return handler(value)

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
# Core: a bad value is an error that invalidates the part.
CoreCelsius = Annotated[Decimal | None, core(number(rules.TEMPERATURE_PLACES), nullable=True)]
CoreLatitude = Annotated[Decimal, core(number(None, *rules.LATITUDE_RANGE))]  # exact
CoreLongitude = Annotated[Decimal, core(number(None, *rules.LONGITUDE_RANGE))]  # exact
# Optional: a bad value becomes None, with a warning.
OptHumidity = Annotated[
    Decimal | None, optional(number(rules.HUMIDITY_PLACES, *rules.HUMIDITY_RANGE))
]
OptLux = Annotated[Decimal | None, optional(number(rules.LIGHT_PLACES, rules.LIGHT_MIN))]
# No accelerometer range: the Tive schema only *describes* X/Y/Z as -1..1, and sample #6
# has Z = 1.001. G has no documented range.
OptAccel = Annotated[Decimal | None, optional(number(rules.ACCELEROMETER_PLACES))]
OptProbe = Annotated[Decimal | None, optional(_probe_celsius)]
OptMetres = Annotated[int | None, optional(_whole_metres)]
OptLocationMethod = Annotated[str | None, optional(_location_method)]
OptText = Annotated[str | None, optional(to_string)]
OptCount = Annotated[int | None, optional(integer(0))]
OptBattery = Annotated[int | None, optional(integer(*rules.BATTERY_RANGE))]
OptDbm = Annotated[Decimal | None, optional(number(rules.CELLULAR_DBM_PLACES, *rules.DBM_RANGE))]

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
