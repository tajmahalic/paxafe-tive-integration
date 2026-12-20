"""The schema refuses invalid rows on its own, so a transformer bug cannot store one.

Expected values here are written out by hand, not computed with app code.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D

import psycopg
import pytest
from psycopg import sql
from psycopg.errors import CheckViolation, ForeignKeyViolation, UniqueViolation

from app.transform import rules
from tests.integration.db_helpers import (
    account_key_event,
    insert,
    location_row,
    select_one,
    sensor_row,
)


def test_valid_rows_are_stored_exactly(db):
    _, event = account_key_event(db)
    s = insert(db, "sensor_readings", sensor_row(event))
    loc = insert(db, "location_readings", location_row(event, latitude=D("40.81159712345678901")))
    cols = [c.name for c in db.execute("SELECT * FROM sensor_readings LIMIT 0").description]
    assert dict(zip(cols, s, strict=True))["temperature"] == D("10.08")
    cols = [c.name for c in db.execute("SELECT * FROM location_readings LIMIT 0").description]
    assert dict(zip(cols, loc, strict=True))["latitude"] == D("40.81159712345678901")  # not rounded


SENSOR_VIOLATIONS = [
    ("humidity", D("100.1")),
    ("humidity", D("-0.1")),
    ("light_level", D("-0.1")),
    ("provider", "tive"),
    ("type", "active"),
    ("device_imei", "35793707156210"),  # 14 digits
    ("device_imei", "35793707156210X"),
    ("timestamp_ms", -1),
    ("timestamp_ms", 253_402_300_800_000),  # year 10000
]

LOCATION_VIOLATIONS = [
    ("latitude", D("90.0000001")),
    ("latitude", D("-90.1")),
    ("longitude", D("180.5")),
    ("longitude", D("-200")),
    ("location_accuracy", -1),
    ("location_accuracy_category", "Unknown"),
    ("location_source", "gps"),
    ("battery_level", 101),
    ("battery_level", -1),
    ("cellular_dbm", D("-49.99")),
    ("cellular_dbm", D("-150.01")),
    ("wifi_access_points", -1),
]


@pytest.mark.parametrize(("column", "value"), SENSOR_VIOLATIONS)
def test_sensor_checks(db, column, value):
    _, event = account_key_event(db)
    with pytest.raises(CheckViolation):
        insert(db, "sensor_readings", sensor_row(event, **{column: value}))


@pytest.mark.parametrize(("column", "value"), LOCATION_VIOLATIONS)
def test_location_checks(db, column, value):
    _, event = account_key_event(db)
    with pytest.raises(CheckViolation):
        insert(db, "location_readings", location_row(event, **{column: value}))


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        ("sensor_readings", "temperature", D("1000000000000000.00")),
        ("sensor_readings", "temperature", D("-1000000000000000.00")),
        ("sensor_readings", "light_level", D("1000000000000000.0")),
        ("sensor_readings", "accel_magnitude", D("-1000000000000000.000")),
        ("sensor_readings", "probe_temperature", D("1000000000000000.00")),
        ("location_readings", "location_accuracy", 1_000_000_000_000_000),
        ("location_readings", "wifi_access_points", 1_000_000_000_000_000),
    ],
)
def test_the_largest_accepted_reading_fits(db, table, column, value):
    """The transformer accepts magnitudes up to 10^15 (rules.MAX_ABS_READING); columns hold them."""
    assert abs(value) == rules.MAX_ABS_READING  # this test's values track the limit
    _, event = account_key_event(db)
    build = sensor_row if table == "sensor_readings" else location_row
    insert(db, table, build(event, **{column: value}))
    assert select_one(db, table, column) == value


def test_a_reading_larger_than_any_column_is_an_error_not_a_silent_change(db):
    _, event = account_key_event(db)
    with pytest.raises(psycopg.errors.NumericValueOutOfRange):
        insert(db, "sensor_readings", sensor_row(event, temperature=D("1E+17")))


@pytest.mark.parametrize(
    ("ms", "expected"),
    [
        (0, datetime(1970, 1, 1, tzinfo=UTC)),
        (1739215646000, datetime(2025, 2, 10, 19, 27, 26, tzinfo=UTC)),  # sample 1
        (1739215646123, datetime(2025, 2, 10, 19, 27, 26, 123000, tzinfo=UTC)),
        (253_402_300_799_999, datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)),
    ],
)
def test_recorded_at_is_generated_exactly_from_timestamp_ms(db, ms, expected):
    _, event = account_key_event(db)
    insert(db, "sensor_readings", sensor_row(event, timestamp_ms=ms))
    insert(db, "location_readings", location_row(event, timestamp_ms=ms))
    assert db.execute("SELECT recorded_at FROM sensor_readings").fetchone()[0] == expected
    assert db.execute("SELECT recorded_at FROM location_readings").fetchone()[0] == expected


def test_recorded_at_cannot_be_written(db):
    _, event = account_key_event(db)
    with pytest.raises(psycopg.errors.GeneratedAlways):
        insert(db, "sensor_readings", sensor_row(event, recorded_at=datetime.now(UTC)))


def test_one_reading_per_natural_key(db):
    _, event = account_key_event(db)
    insert(db, "sensor_readings", sensor_row(event))
    with pytest.raises(UniqueViolation):
        insert(db, "sensor_readings", sensor_row(event, temperature=D("9.00")))


def test_the_same_key_in_another_account_is_a_different_reading(db):
    _, event_478 = account_key_event(db, 478)
    _, event_999 = account_key_event(db, 999)
    insert(db, "sensor_readings", sensor_row(event_478, 478))
    insert(db, "sensor_readings", sensor_row(event_999, 999))
    assert db.execute("SELECT count(*) FROM sensor_readings").fetchone()[0] == 2


def test_a_reading_cannot_point_at_another_accounts_event(db):
    _, event_478 = account_key_event(db, 478)
    account_key_event(db, 999)
    with pytest.raises(ForeignKeyViolation):
        insert(db, "sensor_readings", sensor_row(event_478, 999))


def test_a_reading_must_copy_its_source_events_receive_seq(db):
    _, event = account_key_event(db)
    with pytest.raises(ForeignKeyViolation):
        insert(db, "sensor_readings", sensor_row(event, source_receive_seq=event.receive_seq + 1))


def test_an_event_cannot_use_another_accounts_key(db):
    key_478, _ = account_key_event(db, 478)
    account_key_event(db, 999)
    with pytest.raises(ForeignKeyViolation):
        db.execute(
            """INSERT INTO ingest_events (account_id, api_key_id, payload, payload_sha256)
               VALUES (999, %s, '{}', %s)""",
            (key_478.id, bytes(32)),
        )


def test_events_get_increasing_receive_seq(db):
    _, first = account_key_event(db)
    _, second = account_key_event(db, 999)
    assert second.receive_seq > first.receive_seq


@pytest.mark.parametrize(
    ("column", "value"),
    [("sensor_outcome", "absent"), ("device_imei", "123"), ("errors", "{}"), ("attempts", -1)],
)
def test_ingest_event_checks(db, column, value):
    _, event = account_key_event(db)
    with pytest.raises(CheckViolation):
        query = sql.SQL("UPDATE ingest_events SET {} = %s WHERE id = %s").format(
            sql.Identifier(column)
        )
        db.execute(query, (value, event.id))


def test_a_conflict_is_logged_once_per_pair(db):
    _, kept = account_key_event(db)
    _, losing = account_key_event(db)
    row = {
        "part": "sensor",
        "account_id": 478,
        "provider": "Tive",
        "device_imei": "357937071562104",
        "timestamp_ms": 1739215646000,
        "kept_ingest_event_id": kept.id,
        "losing_ingest_event_id": losing.id,
        "differences": {"temperature": ["10.08", "10.00"]},
    }
    insert(db, "reading_conflicts", row)
    with pytest.raises(UniqueViolation):
        insert(db, "reading_conflicts", row)
    with pytest.raises(CheckViolation):
        insert(db, "reading_conflicts", {**row, "losing_ingest_event_id": kept.id})
