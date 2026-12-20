"""Identity fields are shared: any problem rejects the message (ADR-010, ADR-012)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.transform import transform
from tests.unit.transform_helpers import DELETE, codes, with_fields

D = Decimal
FULLWIDTH_IMEI = "".join(chr(0xFF10 + int(c)) for c in "863257063350583")


def identity_errors(**changes):
    result = transform(with_fields(**changes))
    if result.identity_errors:
        assert result.identity is None
        assert result.sensor is None and result.location is None
    return codes(result.identity_errors)


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (DELETE, "missing"),
        (None, "missing"),
        ("86325706335058", "invalid_format"),  # 14 digits
        ("8632570633505830", "invalid_format"),  # 16 digits
        ("86325706335058A", "invalid_format"),  # letter
        ("", "invalid_format"),
        (" 863257063350583", "invalid_format"),
        (FULLWIDTH_IMEI, "invalid_format"),  # \d would accept these digits
        (863257063350583, "invalid_type"),  # a number, not a string
        (True, "invalid_type"),
    ],
)
def test_bad_device_id(value, code):
    assert identity_errors(DeviceId=value) == [(code, "DeviceId")]


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (DELETE, "missing"),
        (None, "missing"),
        ("", "empty"),
        ("   ", "empty"),
        (571992, "invalid_type"),
        (["A571992"], "invalid_type"),
    ],
)
def test_bad_device_name(value, code):
    assert identity_errors(DeviceName=value) == [(code, "DeviceName")]


def test_device_name_kept_exactly():
    result = transform(with_fields(DeviceName=" A571992 "))
    assert result.identity.device_id == " A571992 "
    assert result.sensor.model_dump()["device_id"] == " A571992 "


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (DELETE, "missing"),
        (None, "missing"),
        (-1, "out_of_range"),
        (D("1739215646000.5"), "invalid_type"),
        (D("1739215646000.0"), "invalid_type"),  # strict: the natural key is never guessed
        ("1739215646000", "invalid_type"),
        (True, "invalid_type"),  # bool is an int in Python
        (False, "invalid_type"),
        (2**63, "out_of_range"),  # beyond int64 milliseconds
        (253_402_300_800_000, "out_of_range"),  # 10000-01-01T00:00:00Z: after year 9999
    ],
)
def test_bad_epoch(value, code):
    assert identity_errors(EntryTimeEpoch=value, EntryTimeUtc=DELETE) == [(code, "EntryTimeEpoch")]


@pytest.mark.parametrize(
    ("epoch", "expected_ms", "converted"),
    [
        (99_999_999_999, 99_999_999_999_000, True),  # just below the threshold: seconds
        (100_000_000_000, 100_000_000_000, False),  # threshold: milliseconds
        (1739215646, 1739215646000, True),
        (1739215646000, 1739215646000, False),
        (0, 0, True),
        (253_402_300_799_999, 253_402_300_799_999, False),  # last ms of year 9999
    ],
)
def test_epoch_seconds_threshold(epoch, expected_ms, converted):
    result = transform(with_fields(EntryTimeEpoch=epoch, EntryTimeUtc=DELETE))
    assert result.identity.timestamp_ms == expected_ms
    assert result.sensor.model_dump()["timestamp"] == expected_ms
    assert result.location.model_dump()["timestamp"] == expected_ms
    assert codes(result.warnings) == (
        [("epoch_seconds_converted", "EntryTimeEpoch")] if converted else []
    )


@pytest.mark.parametrize(
    ("utc", "warning"),
    [
        ("2025-02-10T19:27:26Z", None),
        ("2025-02-10T19:27:27Z", None),  # 1 s: within tolerance
        ("2025-02-10T19:27:28Z", "utc_mismatch"),  # 2 s
        ("2025-02-10T14:27:26-05:00", None),  # same instant, other offset
        ("2025-02-10T14:27:26Z", "utc_mismatch"),  # sample #12's pattern
        ("2025-02-10T19:27:26", "utc_unparseable"),  # no time zone
        ("yesterday", "utc_unparseable"),
        (1739215646, "utc_unparseable"),
        (None, None),
        (DELETE, None),
    ],
)
def test_entry_time_utc_is_only_a_cross_check(utc, warning):
    result = transform(with_fields(EntryTimeUtc=utc))
    assert result.identity.timestamp_ms == 1739215646000  # the epoch always wins
    assert codes(result.warnings) == ([(warning, "EntryTimeUtc")] if warning else [])


def test_all_identity_problems_reported_together():
    errors = identity_errors(DeviceId="123", DeviceName="", EntryTimeEpoch="soon")
    assert errors == [
        ("invalid_format", "DeviceId"),
        ("empty", "DeviceName"),
        ("invalid_type", "EntryTimeEpoch"),
    ]


@pytest.mark.parametrize(
    ("value", "expected"), [(478, 478), (999, 999), (None, None), (DELETE, None)]
)
def test_account_id_passed_through_for_the_ingestion_check(value, expected):
    result = transform(with_fields(AccountId=value))
    assert result.identity.payload_account_id == expected


@pytest.mark.parametrize("value", ["999", D("478.0"), True])
def test_malformed_account_id_rejects_rather_than_skipping_the_account_check(value):
    assert identity_errors(AccountId=value) == [("invalid_type", "AccountId")]


@pytest.mark.parametrize("payload", [None, [], "text", 42, D("1.5"), True])
def test_payload_must_be_an_object(payload):
    result = transform(payload)
    assert result.identity is None
    assert codes(result.identity_errors) == [("invalid_type", "$")]


def test_shipment_device_id_does_not_override_top_level_device_id():
    """ADR-025: sample #1's Shipment.DeviceId is a different IMEI; the top level wins."""
    result = transform(with_fields(1))
    assert result.identity.device_imei == "863257063350583"
    assert with_fields(1)["Shipment"]["DeviceId"] == "866088073468439"
