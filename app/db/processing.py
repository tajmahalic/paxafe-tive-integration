"""Fenced, atomic completion and earliest-received reconciliation."""

from dataclasses import asdict
from decimal import Decimal

from psycopg import Connection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.db.repo import ClaimedEvent
from app.transform.result import Issue, TransformResult

PARTS = ("sensor", "location")
KEY = ("account_id", "provider", "device_imei", "timestamp_ms")


def complete(conn: Connection, event: ClaimedEvent, result: TransformResult) -> bool:
    """T4. Caller owns the transaction. False means this attempt lost its claim."""
    with conn.cursor(row_factory=dict_row) as cur:
        if not cur.execute(
            """SELECT id FROM ingest_events
               WHERE id = %s AND status = 'processing' AND attempts = %s FOR UPDATE""",
            (event.id, event.attempts),
        ).fetchone():
            return False

        identity = result.identity
        if identity and identity.payload_account_id not in (None, event.account_id):
            result = TransformResult(
                identity=None,
                sensor=None,
                location=None,
                identity_errors=(
                    Issue(
                        "account_mismatch",
                        "AccountId",
                        "payload account differs from the API key account",
                    ),
                ),
                warnings=result.warnings,
            )
            identity = None
        records = {
            part: model.model_dump() if model is not None else None
            for part, model in zip(PARTS, (result.sensor, result.location), strict=True)
        }
        errors = [
            {"part": part, **asdict(issue)}
            for part in ("identity", *PARTS)
            for issue in getattr(result, f"{part}_errors")
        ]
        key = (
            (event.account_id, "Tive", identity.device_imei, identity.timestamp_ms)
            if identity
            else None
        )
        cur.execute(
            """UPDATE ingest_events SET provider = %s, device_imei = %s, timestamp_ms = %s,
               sensor_data = %s, location_data = %s, probe_temperature = %s, shipment_id = %s,
               public_shipment_id = %s, errors = %s, warnings = %s, processed_at = now()
               WHERE id = %s""",
            (
                *(key[1:] if key else (None, None, None)),
                *(Jsonb(records[p]) if records[p] is not None else None for p in PARTS),
                result.probe_temperature,
                result.shipment_id,
                result.public_shipment_id,
                Jsonb(errors),
                Jsonb([asdict(issue) for issue in result.warnings]),
                event.id,
            ),
        )

        valid_parts = [part for part in PARTS if records[part] is not None]
        if not valid_parts:
            outcome = "invalid" if identity else None
            _set_outcomes(cur, event.id, outcome, outcome)
            return True

        own = cur.execute("SELECT * FROM ingest_events WHERE id = %s", (event.id,)).fetchone()
        # Upsert locks sensor first, then location, including when the source stays put.
        for part in valid_parts:
            _upsert(cur, part, key, own)
        rows = cur.execute(
            """SELECT * FROM ingest_events WHERE account_id = %s AND provider = %s
                AND device_imei = %s AND timestamp_ms = %s
                AND (id = %s OR status IN ('processed','partial','duplicate','conflict'))
                AND ((%s AND sensor_data IS NOT NULL) OR (%s AND location_data IS NOT NULL))
                ORDER BY receive_seq FOR UPDATE""",
            (*key, event.id, "sensor" in valid_parts, "location" in valid_parts),
        ).fetchall()
        outcomes = {
            row["id"]: {
                part: ("invalid" if row[f"{part}_data"] is None else row[f"{part}_outcome"])
                for part in PARTS
            }
            for row in rows
        }
        for part in valid_parts:
            comparable = [row for row in rows if row[f"{part}_data"] is not None]
            winner = comparable[0]
            kept = _data(part, winner)
            outcomes[winner["id"]][part] = "stored"
            for row in comparable[1:]:
                losing = _data(part, row)
                differences = {
                    field: [
                        format(entry, "f") if isinstance(entry, Decimal) else entry
                        for entry in (value, losing[field])
                    ]
                    for field, value in kept.items()
                    if value != losing[field]
                }
                outcomes[row["id"]][part] = "conflict" if differences else "duplicate"
                if differences:
                    cur.execute(
                        """INSERT INTO reading_conflicts
                           (part, account_id, provider, device_imei, timestamp_ms,
                            kept_ingest_event_id, losing_ingest_event_id, differences)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (part, *key, winner["id"], row["id"], Jsonb(differences)),
                    )
        for row in rows:
            result_outcomes = outcomes[row["id"]]
            _set_outcomes(cur, row["id"], result_outcomes["sensor"], result_outcomes["location"])
    return True


def _set_outcomes(cur, event_id, sensor, location):
    parts = (sensor, location)
    if parts in ((None, None), ("invalid", "invalid")):
        status = "rejected"
    elif "conflict" in parts:
        status = "conflict"
    elif "invalid" in parts:
        status = "partial"
    elif parts == ("duplicate", "duplicate"):
        status = "duplicate"
    else:
        status = "processed"
    cur.execute(
        """UPDATE ingest_events SET status = %s, sensor_outcome = %s, location_outcome = %s
           WHERE id = %s AND (status, sensor_outcome, location_outcome)
                     IS DISTINCT FROM (%s, %s, %s)""",
        (status, sensor, location, event_id, status, sensor, location),
    )


def _data(part, row):
    record = row[f"{part}_data"]
    data = {
        name: value
        for name, value in record.items()
        if name not in ("provider", "device_imei", "timestamp", "accelerometer", "address")
    }
    if part == "sensor":
        accel = record["accelerometer"] or {}
        data.update({f"accel_{field}": accel.get(field) for field in ("x", "y", "z", "magnitude")})
        data["probe_temperature"] = row["probe_temperature"]
    else:
        address = record["address"] or {}
        data.update(
            {
                f"address_{field}": address.get(field)
                for field in ("street", "locality", "state", "country", "postal_code")
            }
        )
        data["address_full"] = address.get("full_address")
        data.update(shipment_id=row["shipment_id"], public_shipment_id=row["public_shipment_id"])
    return data


def _upsert(cur, part, key, row):
    table = sql.Identifier(f"{part}_readings")
    values = dict(zip(KEY, key, strict=True))
    values.update(source_ingest_event_id=row["id"], source_receive_seq=row["receive_seq"])
    values.update(_data(part, row))
    if part == "sensor" and values["tilt"] is not None:
        values["tilt"] = Jsonb(values["tilt"])
    columns = sql.SQL(", ").join(map(sql.Identifier, values))
    assignments = sql.SQL(", ").join(
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(name))
        for name in values
        if name not in KEY
    )
    cur.execute(
        sql.SQL("""INSERT INTO {table} ({columns}) VALUES ({placeholders})
                   ON CONFLICT ({key}) DO UPDATE SET {assignments}, updated_at = now()
                   WHERE EXCLUDED.source_receive_seq < {table}.source_receive_seq""").format(
            table=table,
            columns=columns,
            placeholders=sql.SQL(", ").join(sql.Placeholder() for _ in values),
            key=sql.SQL(", ").join(map(sql.Identifier, KEY)),
            assignments=assignments,
        ),
        tuple(values.values()),
    )
