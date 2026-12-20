"""Tive payload -> PAXAFE location record (px-location-schema.json).

latitude / longitude        <- Location.Latitude / Longitude. Core fields: +-90 / +-180,
                               else the part is invalid. Exact value kept (no dp in spec).
location_accuracy           <- Location.Accuracy.Meters, whole metres half-up, >= 0
location_accuracy_category  <- from location_accuracy: <=50 High, <=500 Medium, else Low
location_source             <- Location.LocationMethod: gps/wifi/cell -> GPS/WiFi/Cellular
address                     <- Location.FormattedAddress, best-effort parse (address.py)
battery_level               <- Battery.Percentage, integer 0-100
cellular_dbm                <- Cellular.Dbm, 2 dp, -150..-50
wifi_access_points          <- Location.WifiAccessPointUsedCount, integer >= 0
altitude, cellular_network_type, cellular_operator: null (Tive doesn't provide them)
(ours) shipment_id / public_shipment_id <- ShipmentId / PublicShipmentId, strings

Every optional field that is the wrong type or out of range becomes null with a warning
(ADR-026). Unmapped Tive fields (GeolocationSourceName, CellTowerUsedCount,
SignalStrength, Shipment.*) stay in the raw payload only.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.transform import rules
from app.transform.address import parse_address
from app.transform.fields import (
    FieldProblem,
    check_range,
    child,
    optional,
    optional_object,
    read_decimal,
    read_integer,
    read_object,
    read_string,
    round_value,
)
from app.transform.models import Address, LocationRecord
from app.transform.result import Identity, Issue, LocationPart


def _coordinate(
    location: dict[str, Any] | None,
    key: str,
    bounds: tuple[Decimal, Decimal],
    errors: list[Issue],
    warnings: list[Issue],
) -> Decimal | None:
    field = f"Location.{key}"
    if location is None:
        return None  # the Location error is already recorded
    if location.get(key) is None:  # the Tive schema requires a number; null is not one
        errors.append(Issue("missing", field, f"{field} is required"))
        return None
    raw = location[key]
    try:
        value = check_range(read_decimal(raw, field, warnings), *bounds, raw)
    except FieldProblem as problem:
        errors.append(problem.issue(field))
        return None
    return value.copy_abs() if value.is_zero() else value  # -0.0 -> 0.0


def _accuracy(location: dict[str, Any] | None, warnings: list[Issue]) -> int | None:
    accuracy = optional_object("Location.Accuracy", child(location, "Accuracy"), warnings)
    field = "Location.Accuracy.Meters"

    def read(raw: Any) -> int:
        exact = check_range(read_decimal(raw, field, warnings), Decimal(0), None, raw)
        return int(round_value(exact, 0, raw))

    return optional(field, child(accuracy, "Meters"), read, warnings)


def accuracy_category(metres: int | None) -> str | None:
    if metres is None:
        return None
    if metres <= rules.ACCURACY_HIGH_MAX_M:
        return "High"
    if metres <= rules.ACCURACY_MEDIUM_MAX_M:
        return "Medium"
    return "Low"


def _location_source(location: dict[str, Any] | None, warnings: list[Issue]) -> str | None:
    def read(raw: Any) -> str:
        method = read_string(raw)
        if method not in rules.LOCATION_SOURCES:
            raise FieldProblem("unknown_value", f"unknown LocationMethod {method!r}", raw)
        return rules.LOCATION_SOURCES[method]

    return optional("Location.LocationMethod", child(location, "LocationMethod"), read, warnings)


def _address(location: dict[str, Any] | None, warnings: list[Issue]) -> Address | None:
    formatted = optional(
        "Location.FormattedAddress", child(location, "FormattedAddress"), read_string, warnings
    )
    if formatted is None or not formatted.strip():
        return None  # missing, null or blank: no address
    return parse_address(formatted)


def _battery(payload: dict[str, Any], warnings: list[Issue]) -> int | None:
    battery = optional_object("Battery", payload.get("Battery"), warnings)
    field = "Battery.Percentage"
    return optional(
        field,
        child(battery, "Percentage"),
        lambda raw: check_range(read_integer(raw, field, warnings), *rules.BATTERY_RANGE, raw),
        warnings,
    )


def _cellular_dbm(payload: dict[str, Any], warnings: list[Issue]) -> Decimal | None:
    cellular = optional_object("Cellular", payload.get("Cellular"), warnings)
    field = "Cellular.Dbm"

    def read(raw: Any) -> Decimal:
        exact = check_range(read_decimal(raw, field, warnings), *rules.DBM_RANGE, raw)
        return round_value(exact, rules.CELLULAR_DBM_PLACES, raw)

    return optional(field, child(cellular, "Dbm"), read, warnings)


def _wifi_access_points(location: dict[str, Any] | None, warnings: list[Issue]) -> int | None:
    field = "Location.WifiAccessPointUsedCount"
    return optional(
        field,
        child(location, "WifiAccessPointUsedCount"),
        lambda raw: check_range(read_integer(raw, field, warnings), 0, None, raw),
        warnings,
    )


def build_location(
    payload: dict[str, Any], identity: Identity, warnings: list[Issue]
) -> tuple[LocationPart | None, list[Issue]]:
    errors: list[Issue] = []
    location: dict[str, Any] | None = None
    if payload.get("Location") is None:
        errors.append(Issue("missing", "Location", "Location is required"))
    else:
        try:
            location = read_object(payload["Location"])
        except FieldProblem as problem:
            errors.append(problem.issue("Location"))

    latitude = _coordinate(location, "Latitude", rules.LATITUDE_RANGE, errors, warnings)
    longitude = _coordinate(location, "Longitude", rules.LONGITUDE_RANGE, errors, warnings)
    accuracy = _accuracy(location, warnings)
    source = _location_source(location, warnings)
    address = _address(location, warnings)
    battery = _battery(payload, warnings)
    dbm = _cellular_dbm(payload, warnings)
    wifi = _wifi_access_points(location, warnings)
    shipment_id = optional("ShipmentId", payload.get("ShipmentId"), read_string, warnings)
    public_id = optional("PublicShipmentId", payload.get("PublicShipmentId"), read_string, warnings)
    if errors or latitude is None or longitude is None:
        return None, errors
    record = LocationRecord(
        device_id=identity.device_id,
        device_imei=identity.device_imei,
        timestamp=identity.timestamp_ms,
        provider=rules.PROVIDER,
        type=rules.DEVICE_TYPE,
        latitude=latitude,
        longitude=longitude,
        altitude=None,
        location_accuracy=accuracy,
        location_accuracy_category=accuracy_category(accuracy),
        location_source=source,
        address=address,
        battery_level=battery,
        cellular_dbm=dbm,
        cellular_network_type=None,
        cellular_operator=None,
        wifi_access_points=wifi,
    )
    return LocationPart(record, shipment_id, public_id), errors
