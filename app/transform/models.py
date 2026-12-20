"""The two PAXAFE records the transformer produces, as pydantic models.

They mirror the supplied JSON Schemas field for field:
- SensorRecord   <-> tests/fixtures/supplied/px-sensor-schema.json
- LocationRecord <-> tests/fixtures/supplied/px-location-schema.json

The JSON Schemas stay the authority. tests/unit/test_transform_models.py fails if a
model and its schema disagree on field names, nesting, nullability, base type, allowed
values or numeric bounds.

Every model is:
- strict: values must already have the right type ("10.5" is not a number, 1 is not
  True). The Tive payload is read and normalized before these are built;
- frozen: a record cannot be changed after it is built;
- closed (extra="forbid"): a misspelt or unknown field is an error.

Numbers that PAXAFE rounds are Decimal, so the stored value is exact (10.08, not
10.0799999...). `model_dump()` keeps the Decimals (for Postgres and tests);
`model_dump_json()` writes them as JSON numbers, as the px schemas require (pydantic's
default would write the string "10.08").
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

# A Decimal that is written as a JSON number rather than a string.
Number = Annotated[Decimal, PlainSerializer(float, return_type=float, when_used="json")]

# Allowed values copied from the px schemas' enums.
Provider = Literal["Paxafe", "Tive", "TagnTrac", "Others", "Elpro", "kn", "peli", "tempmate"]
DeviceType = Literal["Passive", "Active", "ELD", "AIS", "ADS"]
AccuracyCategory = Literal["High", "Medium", "Low"]


class PxModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Accelerometer(PxModel):
    x: Number | None  # g, 3 dp
    y: Number | None
    z: Number | None
    magnitude: Number | None  # <- Tive's G


class Tilt(PxModel):
    """In the px schema, but Tive sends no tilt data, so the transformer never builds one."""

    x: Number | None
    y: Number | None
    z: Number | None
    tilt: Number | None


class SensorRecord(PxModel):
    # Identity, shared with LocationRecord
    device_id: str  # <- DeviceName
    device_imei: str  # <- DeviceId (15-digit IMEI)
    timestamp: int = Field(ge=0)  # <- EntryTimeEpoch, milliseconds since 1970 UTC
    provider: Provider  # we always send "Tive"
    type: DeviceType  # we always send "Active"
    # Readings
    temperature: Number | None  # Celsius, 2 dp; the key is required but null is allowed
    humidity: Number | None  # percent, 1 dp
    light_level: Number | None  # lux, 1 dp
    accelerometer: Accelerometer | None
    tilt: Tilt | None  # always None (Tive has no tilt)
    box_open: bool | None  # always None (Tive has no box sensor)


class Address(PxModel):
    street: str | None
    locality: str | None  # city
    state: str | None
    country: str | None
    postal_code: str | None
    full_address: str | None  # Tive's FormattedAddress, always kept as sent


class LocationRecord(PxModel):
    # Identity, shared with SensorRecord
    device_id: str  # <- DeviceName
    device_imei: str  # <- DeviceId (15-digit IMEI)
    timestamp: int = Field(ge=0)  # <- EntryTimeEpoch, milliseconds since 1970 UTC
    provider: Provider  # we always send "Tive"
    type: DeviceType  # we always send "Active"
    # Position
    latitude: Number = Field(ge=-90, le=90)  # kept exact (no rounding)
    longitude: Number = Field(ge=-180, le=180)  # kept exact
    altitude: Number | None  # always None (Tive has no altitude)
    location_accuracy: int | None  # whole metres
    location_accuracy_category: AccuracyCategory | None  # <=50 m High, <=500 m Medium
    location_source: str | None  # "GPS", "WiFi" or "Cellular"
    address: Address | None
    # Device and network
    battery_level: int | None = Field(ge=0, le=100)  # percent
    cellular_dbm: Number | None  # signal strength, 2 dp
    cellular_network_type: str | None  # always None (not in the Tive payload)
    cellular_operator: str | None  # always None (not in the Tive payload)
    wifi_access_points: int | None  # <- Location.WifiAccessPointUsedCount
