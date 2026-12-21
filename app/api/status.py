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

from fastapi import APIRouter, Depends, Request, Response, Security

from app.api.auth import API_KEY_SCHEME, authenticate
from app.api.models import ErrorResponse, IngestionStatusResponse
from app.api.responses import ApiError, json_response
from app.db import repo

router = APIRouter()

ERROR_GROUPS = ("identity", "sensor", "location", "processing")

STATUS_DESCRIPTION = """The event's current state. Statuses:

| Status | Meaning | Terminal? |
|---|---|---|
| `received` | Saved; not yet on the queue (the sweeper re-sends it) | no |
| `queued` | On the queue, waiting for a worker | no |
| `processing` | A worker is transforming and storing it | no |
| `processed` | Valid records stored, or the same as stored ones; none in conflict | yes |
| `partial` | One record invalid; the other stored or a duplicate | yes |
| `duplicate` | Every record is the same as one already stored for this device and time | yes |
| `conflict` | A record differs from the one stored for this device and time | yes |
| `rejected` | Identity or account unusable, or both records invalid: nothing stored | yes |
| `failed` | Processing gave up after the retry limit | yes |

Poll until the status is terminal. Two caveats: a later event for the same device and
time can still change `processed`, `partial`, `duplicate` or `conflict` (the earliest
received event keeps the reading), and an operator redrive can move `failed` back to
processing.

`outcomes` is also null for an event rejected before its records were built (identity
or account mismatch) and for a `failed` event.

While the event is pending, `outcomes`, `sensor` and `location` are null, the error groups
and `warnings` are empty, every `metadata` value is null and `conflicts` is empty."""


@router.get(
    "/api/ingestions/{event_id}",
    response_model=IngestionStatusResponse,
    dependencies=[Security(API_KEY_SCHEME)],
    summary="Poll what happened to one webhook delivery",
    responses={
        200: {"description": STATUS_DESCRIPTION},
        401: {"model": ErrorResponse, "description": "Missing, unknown or revoked API key."},
        404: {
            "model": ErrorResponse,
            "description": (
                "No ingestion with this id in the API key's account. Another account's id "
                "and a malformed id get the same answer."
            ),
        },
        503: {"model": ErrorResponse, "description": "The database is unavailable; retry."},
    },
)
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
