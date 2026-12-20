"""transform(): one Tive payload -> TransformResult. Pure and deterministic (ADR-011).

Steps:
1. The payload must be a JSON object.
2. Identity (DeviceId, DeviceName, EntryTimeEpoch, AccountId). Any problem rejects the
   message, and neither part is built (ADR-010).
3. Sensor and location are built independently; either can be invalid alone.

The payload is never modified, and nothing outside it (clock, environment, earlier
messages) affects the result.
"""

from __future__ import annotations

from typing import Any

from app.transform.identity import read_identity
from app.transform.location import build_location
from app.transform.result import Issue, TransformResult
from app.transform.sensor import build_sensor


def transform(payload: Any) -> TransformResult:
    if not isinstance(payload, dict):
        kind = "null" if payload is None else type(payload).__name__
        error = Issue("invalid_type", "$", f"payload must be a JSON object, got {kind}")
        return TransformResult(None, None, None, identity_errors=(error,))

    warnings: list[Issue] = []
    # Identity: which device sent this and when. DeviceName -> device_id, DeviceId (the
    # IMEI) -> device_imei, EntryTimeEpoch -> timestamp in ms (when the tracker took the
    # reading), plus AccountId if present. Every record needs these, so any problem here
    # rejects the whole message.
    identity, identity_errors = read_identity(payload, warnings)
    if identity is None:
        return TransformResult(
            None, None, None, identity_errors=tuple(identity_errors), warnings=tuple(warnings)
        )

    sensor, sensor_errors = build_sensor(payload, identity, warnings)
    location, location_errors = build_location(payload, identity, warnings)
    return TransformResult(
        identity=identity,
        sensor=sensor,
        location=location,
        sensor_errors=tuple(sensor_errors),
        location_errors=tuple(location_errors),
        warnings=tuple(warnings),
    )
