"""TivePayload -> PAXAFE LocationRecord (px-location-schema.json).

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
(ours, on TransformResult) shipment_id / public_shipment_id <- ShipmentId / PublicShipmentId

TivePayload holds the exact values Tive sent, already range-checked; every optional field
that was the wrong type or out of range is None there, with a warning (ADR-026).
Rounding to the PAXAFE precision happens here, half away from zero (ADR-014).
Unmapped Tive fields (GeolocationSourceName, CellTowerUsedCount, SignalStrength,
Shipment.*) stay in the raw payload only.
"""

from __future__ import annotations

from decimal import Decimal

from app.transform import rules
from app.transform.address import parse_address
from app.transform.models import Address, LocationRecord
from app.transform.payload import TivePayload
from app.transform.result import Identity
from app.transform.rounding import round_or_none, round_to_int


def accuracy_category(metres: int | None) -> str | None:
    if metres is None:
        return None
    if metres <= rules.ACCURACY_HIGH_MAX_M:
        return "High"
    if metres <= rules.ACCURACY_MEDIUM_MAX_M:
        return "Medium"
    return "Low"


def _no_negative_zero(value: Decimal) -> Decimal:
    return value.copy_abs() if value.is_zero() else value  # -0.0 -> 0.0


def _address(formatted: str | None) -> Address | None:
    if formatted is None or not formatted.strip():
        return None  # missing, null or blank: no address
    return parse_address(formatted)


def build_location(tive: TivePayload, identity: Identity) -> LocationRecord:
    """Only called when the Location section was valid."""
    location = tive.Location
    if location is None:
        raise ValueError("build_location needs a valid Location section")
    metres = location.Accuracy.Meters if location.Accuracy else None
    accuracy = round_to_int(metres) if metres is not None else None  # whole metres
    method = location.LocationMethod
    return LocationRecord(
        device_id=identity.device_id,
        device_imei=identity.device_imei,
        timestamp=identity.timestamp_ms,
        provider=rules.PROVIDER,
        type=rules.DEVICE_TYPE,
        latitude=_no_negative_zero(location.Latitude),  # exact: px gives no dp
        longitude=_no_negative_zero(location.Longitude),
        altitude=None,
        location_accuracy=accuracy,
        location_accuracy_category=accuracy_category(accuracy),
        location_source=rules.LOCATION_SOURCES[method] if method is not None else None,
        address=_address(location.FormattedAddress),
        battery_level=tive.Battery.Percentage if tive.Battery else None,
        cellular_dbm=round_or_none(
            tive.Cellular.Dbm if tive.Cellular else None, rules.CELLULAR_DBM_PLACES
        ),
        cellular_network_type=None,
        cellular_operator=None,
        wifi_access_points=location.WifiAccessPointUsedCount,
    )
