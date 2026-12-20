"""transform(): one Tive payload -> TransformResult. Pure and deterministic (ADR-011).

Steps:
1. The payload must be a JSON object.
2. Validate it as a TivePayload (payload.py). Validation fails only for identity
   problems (DeviceId, DeviceName, EntryTimeEpoch, AccountId): every record needs these,
   so the message is rejected and neither part is built (ADR-010).
3. Otherwise build each part whose section was valid: Temperature for the sensor
   record, Location for the location record. Either can be invalid alone.

The payload is never modified, and nothing outside it (clock, environment, earlier
messages) affects the result.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.transform.location import build_location
from app.transform.payload import ReadContext, TivePayload, issues_from
from app.transform.result import Identity, Issue, TransformResult
from app.transform.sensor import build_sensor, probe_temperature


def transform(payload: Any) -> TransformResult:
    if not isinstance(payload, dict):
        kind = "null" if payload is None else type(payload).__name__
        error = Issue("invalid_type", "$", f"payload must be a JSON object, got {kind}")
        return TransformResult(None, None, None, identity_errors=(error,))

    ctx = ReadContext()
    try:
        tive = TivePayload.model_validate(payload, context=ctx)
    except ValidationError as exc:
        return TransformResult(
            None,
            None,
            None,
            identity_errors=tuple(issues_from(exc)),
            warnings=tuple(ctx.identity_warnings),
        )

    identity = Identity(
        device_id=tive.DeviceName,
        device_imei=tive.DeviceId,
        timestamp_ms=tive.EntryTimeEpoch,
        payload_account_id=tive.AccountId,
    )
    sensor_errors = ctx.errors["sensor"]
    location_errors = ctx.errors["location"]
    sensor_ok, location_ok = not sensor_errors, not location_errors
    return TransformResult(
        identity=identity,
        sensor=build_sensor(tive, identity) if sensor_ok else None,
        location=build_location(tive, identity) if location_ok else None,
        probe_temperature=probe_temperature(tive) if sensor_ok else None,
        shipment_id=tive.ShipmentId if location_ok else None,
        public_shipment_id=tive.PublicShipmentId if location_ok else None,
        sensor_errors=tuple(sensor_errors),
        location_errors=tuple(location_errors),
        warnings=tuple(ctx.identity_warnings + ctx.warnings),
    )
