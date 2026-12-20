"""GET /api/ingestions/{id}: what happened to one received message (ADR-030, ADR-031).

Account-scoped: `404` for an unknown id and for another account's id alike, so ids from
other accounts are never revealed. A malformed id is also `404`.

Before the worker has processed an event (status `received`, `queued` or `processing`),
the response has `outcomes: null`, empty error groups and warnings, `sensor`/`location`
null, every `metadata` value null and `conflicts: []`. Phase 4 fills them in.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.api.auth import authenticate
from app.api.responses import ApiError, json_response
from app.db import repo

router = APIRouter()

ERROR_GROUPS = ("identity", "sensor", "location", "processing")


@router.get("/api/ingestions/{event_id}")
def get_ingestion(
    event_id: str, request: Request, key: Annotated[repo.ApiKey, Depends(authenticate)]
) -> Response:
    try:
        parsed = UUID(event_id)
    except ValueError:
        raise _not_found() from None
    with request.app.state.pool.connection() as conn:
        event = repo.get_ingestion(conn, parsed, key.account_id)
    if event is None:
        raise _not_found()
    return json_response(ingestion_body(event))


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "no ingestion with this id for this API key's account")


def ingestion_body(event: dict[str, Any]) -> dict[str, Any]:
    sensor_outcome, location_outcome = event["sensor_outcome"], event["location_outcome"]
    outcomes = (
        None
        if sensor_outcome is None and location_outcome is None
        else {"sensor": sensor_outcome, "location": location_outcome}
    )
    return {
        "ingest_event_id": str(event["id"]),
        "status": event["status"],
        "received_at": _iso(event["received_at"]),
        "status_changed_at": _iso(event["status_changed_at"]),
        "attempts": event["attempts"],
        "outcomes": outcomes,
        "errors": group_errors(event["errors"]),
        "warnings": event["warnings"],
        "sensor": event["sensor_data"],
        "location": event["location_data"],
        # Our own columns, kept apart so `sensor`/`location` stay exactly the px records.
        "metadata": {
            "probe_temperature": (
                format(event["probe_temperature"], "f")
                if event["probe_temperature"] is not None
                else None
            ),
            "shipment_id": event["shipment_id"],
            "public_shipment_id": event["public_shipment_id"],
        },
        "conflicts": [
            {
                "part": c["part"],
                "kept_ingest_event_id": str(c["kept_ingest_event_id"]),
                "losing_ingest_event_id": str(c["losing_ingest_event_id"]),
                "differences": c["differences"],
                "detected_at": c["detected_at"],
            }
            for c in event["conflicts"]
        ],
    }


def group_errors(errors: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Stored errors carry a `part` (identity, sensor or location). Anything else, such as
    a worker failure recorded by T5, is a `processing` error."""
    groups: dict[str, list[dict[str, Any]]] = {name: [] for name in ERROR_GROUPS}
    for error in errors:
        part = error.get("part")
        issue = {k: v for k, v in error.items() if k != "part"}
        groups[part if part in ("identity", "sensor", "location") else "processing"].append(issue)
    return groups


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
