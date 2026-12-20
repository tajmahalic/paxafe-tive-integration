"""Helpers that build valid rows, so each test changes only the value it is about."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from app.db import repo

IMEI = "357937071562104"


def account_key_event(conn, account_id: int = 478):
    """An account, a key and one received event. Returns (api_key, event)."""
    repo.ensure_account(conn, account_id, f"Account {account_id}")
    _, key = repo.create_api_key(conn, account_id, "test")
    event = repo.insert_event(conn, key, {"DeviceId": IMEI}, hashlib.sha256(b"{}").digest())
    return key, event


def sensor_row(event, account_id: int = 478, **overrides: Any) -> dict[str, Any]:
    row = {
        "account_id": account_id,
        "source_ingest_event_id": event.id,
        "source_receive_seq": event.receive_seq,
        "provider": "Tive",
        "type": "Active",
        "device_id": "A571992",
        "device_imei": IMEI,
        "timestamp_ms": 1739215646000,
        "temperature": Decimal("10.08"),
        "humidity": Decimal("38.8"),
        "light_level": Decimal("0.0"),
        "accel_x": Decimal("-0.484"),
        "accel_y": Decimal("0.547"),
        "accel_z": Decimal("0.688"),
        "accel_magnitude": Decimal("0.990"),
        "tilt": None,
        "box_open": None,
        "probe_temperature": None,
    }
    row.update(overrides)
    return row


def location_row(event, account_id: int = 478, **overrides: Any) -> dict[str, Any]:
    row = {
        "account_id": account_id,
        "source_ingest_event_id": event.id,
        "source_receive_seq": event.receive_seq,
        "provider": "Tive",
        "type": "Active",
        "device_id": "A571992",
        "device_imei": IMEI,
        "timestamp_ms": 1739215646000,
        "latitude": Decimal("40.811597"),
        "longitude": Decimal("-73.92946"),
        "location_accuracy": 23,
        "location_accuracy_category": "High",
        "location_source": "WiFi",
        "battery_level": 65,
        "cellular_dbm": Decimal("-100.00"),
        "wifi_access_points": 5,
        "shipment_id": "SHIP-1",
    }
    row.update(overrides)
    return row


def insert(conn, table: str, row: dict[str, Any]):
    query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING *").format(
        sql.Identifier(table),
        sql.SQL(", ").join(map(sql.Identifier, row)),
        sql.SQL(", ").join(sql.Placeholder() * len(row)),
    )
    values = [Jsonb(v) if isinstance(v, dict | list) else v for v in row.values()]
    return conn.execute(query, values).fetchone()


def select_one(conn, table: str, column: str):
    """The value of `column` in the table's only row."""
    query = sql.SQL("SELECT {} FROM {}").format(sql.Identifier(column), sql.Identifier(table))
    return conn.execute(query).fetchone()[0]
