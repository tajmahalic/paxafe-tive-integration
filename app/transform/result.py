"""Structured transformation results.

Four kinds of finding, kept apart on purpose (ADR-010, ADR-026):

- identity_errors: a shared field is unusable, so neither part is built;
- sensor_errors / location_errors: that record is invalid, the other may still be valid;
- warnings: a value was normalized (coerced, converted, nulled) and the part kept.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.transform.models import LocationRecord, SensorRecord


@dataclass(frozen=True)
class Issue:
    code: str  # stable machine-readable reason, e.g. "out_of_range"
    field: str  # dotted path in the Tive payload, e.g. "Location.Latitude"
    message: str  # human-readable explanation
    raw: Any = None  # the offending input value (a copy), when there is one


@dataclass(frozen=True)
class Identity:
    device_id: str  # <- DeviceName
    device_imei: str  # <- DeviceId
    timestamp_ms: int  # <- EntryTimeEpoch, normalized to milliseconds
    payload_account_id: int | None  # AccountId if present; checked at ingestion (ADR-018)


@dataclass(frozen=True)
class TransformResult:
    identity: Identity | None
    sensor: SensorRecord | None  # the PAXAFE sensor record, or None if invalid
    location: LocationRecord | None  # the PAXAFE location record, or None if invalid
    # Our own columns, stored beside the PAXAFE records but not part of them (the px
    # schemas don't have these fields). None whenever their record is None.
    probe_temperature: Decimal | None = None  # goes with the sensor record
    shipment_id: str | None = None  # go with the location record
    public_shipment_id: str | None = None
    identity_errors: tuple[Issue, ...] = ()
    sensor_errors: tuple[Issue, ...] = ()
    location_errors: tuple[Issue, ...] = ()
    warnings: tuple[Issue, ...] = ()

    @property
    def identity_ok(self) -> bool:
        return self.identity is not None
