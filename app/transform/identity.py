"""Shared identity fields: DeviceId, DeviceName, EntryTimeEpoch (+ AccountId, EntryTimeUtc).

Both PAXAFE records need device_id, device_imei and timestamp, so a problem here
rejects the whole message (ADR-010). Every identity problem is reported, not just the first.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from app.transform import rules
from app.transform.result import Identity, Issue

_IMEI = re.compile(rules.IMEI_PATTERN)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _missing(field: str) -> Issue:
    return Issue("missing", field, f"{field} is required")


def _device_imei(payload: dict[str, Any], errors: list[Issue]) -> str | None:
    if "DeviceId" not in payload or payload["DeviceId"] is None:
        errors.append(_missing("DeviceId"))
        return None
    raw = payload["DeviceId"]
    if not isinstance(raw, str):
        # A JSON number would lose leading zeros and isn't what the schema allows.
        errors.append(Issue("invalid_type", "DeviceId", "DeviceId must be a string", raw))
        return None
    if not _IMEI.fullmatch(raw):
        errors.append(
            Issue("invalid_format", "DeviceId", "DeviceId must be exactly 15 digits", raw)
        )
        return None
    return raw


def _device_id(payload: dict[str, Any], errors: list[Issue]) -> str | None:
    if "DeviceName" not in payload or payload["DeviceName"] is None:
        errors.append(_missing("DeviceName"))
        return None
    raw = payload["DeviceName"]
    if not isinstance(raw, str):
        errors.append(Issue("invalid_type", "DeviceName", "DeviceName must be a string", raw))
        return None
    if not raw.strip():
        errors.append(Issue("empty", "DeviceName", "DeviceName must not be blank", raw))
        return None
    return raw  # kept exactly as sent


def _timestamp_ms(
    payload: dict[str, Any], errors: list[Issue], warnings: list[Issue]
) -> int | None:
    if "EntryTimeEpoch" not in payload or payload["EntryTimeEpoch"] is None:
        errors.append(_missing("EntryTimeEpoch"))
        return None
    raw = payload["EntryTimeEpoch"]
    # Strict on purpose: this is part of the natural key, so no string or float guessing.
    if isinstance(raw, bool) or not isinstance(raw, int):
        errors.append(
            Issue("invalid_type", "EntryTimeEpoch", "EntryTimeEpoch must be an integer", raw)
        )
        return None
    if raw < 0:
        errors.append(Issue("out_of_range", "EntryTimeEpoch", "EntryTimeEpoch is negative", raw))
        return None
    ms = raw
    if raw < rules.EPOCH_SECONDS_BELOW:  # ADR-012 (assumption)
        ms = raw * 1000
        warnings.append(
            Issue(
                "epoch_seconds_converted",
                "EntryTimeEpoch",
                f"{raw} looks like epoch seconds; multiplied by 1000 to {ms} ms",
                raw,
            )
        )
    if ms > rules.MAX_TIMESTAMP_MS:
        errors.append(
            Issue("out_of_range", "EntryTimeEpoch", "EntryTimeEpoch exceeds int64 ms", raw)
        )
        return None
    return ms


def _check_utc(payload: dict[str, Any], timestamp_ms: int, warnings: list[Issue]) -> None:
    """EntryTimeUtc is informational: the epoch always wins (ADR-012)."""
    raw = payload.get("EntryTimeUtc")
    if raw is None:
        return
    try:
        if not isinstance(raw, str):
            raise ValueError("not a string")
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            raise ValueError("no time zone")
    except ValueError as exc:
        warnings.append(
            Issue("utc_unparseable", "EntryTimeUtc", f"cannot read EntryTimeUtc ({exc})", raw)
        )
        return
    utc_ms = (parsed - _EPOCH) // timedelta(milliseconds=1)
    diff_ms = utc_ms - timestamp_ms
    if abs(diff_ms) > rules.UTC_TOLERANCE_MS:
        warnings.append(
            Issue(
                "utc_mismatch",
                "EntryTimeUtc",
                f"EntryTimeUtc differs from EntryTimeEpoch by {diff_ms / 3_600_000:+.4g} h "
                f"({diff_ms:+d} ms); EntryTimeEpoch used",
                raw,
            )
        )


def _payload_account_id(payload: dict[str, Any], errors: list[Issue]) -> int | None:
    raw = payload.get("AccountId")
    if raw is None:
        return None  # absent: the API key's account is used (ADR-018)
    if isinstance(raw, bool) or not isinstance(raw, int):
        # Refuse rather than ignore: ignoring "999" would skip the account check.
        errors.append(Issue("invalid_type", "AccountId", "AccountId must be an integer", raw))
        return None
    return raw


def read_identity(
    payload: dict[str, Any], warnings: list[Issue]
) -> tuple[Identity | None, list[Issue]]:
    errors: list[Issue] = []
    imei = _device_imei(payload, errors)
    device_id = _device_id(payload, errors)
    timestamp_ms = _timestamp_ms(payload, errors, warnings)
    account_id = _payload_account_id(payload, errors)
    if timestamp_ms is not None:
        _check_utc(payload, timestamp_ms, warnings)
    if errors or imei is None or device_id is None or timestamp_ms is None:
        return None, errors
    return Identity(device_id, imei, timestamp_ms, account_id), errors
