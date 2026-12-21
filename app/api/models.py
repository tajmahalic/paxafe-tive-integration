"""Pydantic models of every HTTP response body, for the OpenAPI document (ADR-032).

They are documentation, not the serialization path. The endpoints build plain dicts and
write them with the exact JSON writer (`app/api/responses.py`), so Decimals go out exactly
and a status poll does not revalidate records that were validated before they were
stored. tests/integration/test_api_contracts.py checks real responses against the
OpenAPI schemas generated from these models, so the two cannot drift apart.

`sensor` and `location` are the transformer's own `SensorRecord` and `LocationRecord`, so
Swagger shows the PAXAFE schemas without a second copy of them.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, WithJsonSchema

from app.transform.models import LocationRecord, SensorRecord

EventId = Annotated[UUID, WithJsonSchema({"type": "string", "format": "uuid"})]
# Any JSON value. Numbers in it are written exactly (Decimal), so the schema is left open.
AnyJson = Annotated[Any, WithJsonSchema({"description": "Any JSON value."})]
Timestamp = Annotated[
    datetime,
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
            "description": "UTC, with a `Z` suffix.",
            "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{6})?Z$",
            "examples": ["2026-12-20T10:00:00.123456Z"],
        }
    ),
]

IngestionStatus = Literal[
    "received",
    "queued",
    "processing",
    "processed",
    "partial",
    "duplicate",
    "conflict",
    "rejected",
    "failed",
]
PENDING_STATUSES = ("received", "queued", "processing")
TERMINAL_STATUSES = ("processed", "partial", "duplicate", "conflict", "rejected", "failed")
PartOutcome = Literal["stored", "duplicate", "conflict", "invalid"]
ErrorCode = Literal[
    "missing_api_key",
    "invalid_api_key",
    "invalid_json",
    "not_an_object",
    "too_deep",
    "unstorable_text",
    "number_out_of_range",
    "body_too_large",
    "not_found",
    "database_unavailable",
    "bad_request",
]


class ApiModel(BaseModel):
    """Closed (`additionalProperties: false`): a body with a field the contract does not
    name fails the contract tests."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# --- POST /api/webhook/tive ----------------------------------------------------


class WebhookResponse(ApiModel):
    """202: the raw payload is committed. It is processed asynchronously."""

    ingest_event_id: EventId
    status: Literal["queued", "received"] = Field(
        description=(
            "`queued`: the event id is on SQS. `received`: SQS was unavailable; the "
            "sweeper enqueues it within minutes. Either way the event is safe, so do not "
            "resend. This reports the hand-off to the queue, not the live state: poll "
            "`status_url` for that."
        )
    )
    status_url: str = Field(
        description="Path, relative to the API base URL, of this event's status.",
        examples=["/api/ingestions/5e000d61-7caa-435a-b4c1-2f0e8a3d6b9a"],
    )


# --- GET /api/ingestions/{id} --------------------------------------------------


class Outcomes(ApiModel):
    """What happened to each PAXAFE record. Null as a whole until the worker finishes."""

    sensor: PartOutcome
    location: PartOutcome


class Issue(ApiModel):
    """A validation finding from the transformer, or a value it normalized (a warning)."""

    code: str = Field(examples=["out_of_range", "numeric_string_coerced", "missing"])
    field: str = Field(
        description="Dotted path in the Tive payload.", examples=["Location.Latitude"]
    )
    message: str
    raw: AnyJson = Field(
        description="The offending input value, when there is one. Numbers are exact."
    )


class ProcessingError(ApiModel):
    """A failure of processing itself (retry or recovery limit), not of the payload."""

    code: str = Field(
        description=(
            "`processing_failed` (the worker's retry limit) or `attempts_exhausted` (the "
            "sweeper's recovery limit)."
        ),
        examples=["processing_failed", "attempts_exhausted"],
    )
    message: str


class ErrorGroups(ApiModel):
    """Errors grouped by where they apply. All four groups are always present."""

    identity: list[Issue] = Field(description="DeviceId, DeviceName, timestamp or AccountId.")
    sensor: list[Issue]
    location: list[Issue]
    processing: list[ProcessingError]


class Metadata(ApiModel):
    """Our own fields, kept beside the PAXAFE records (the px schemas do not have them)."""

    probe_temperature: str | None = Field(
        description="Probe temperature in Celsius as an exact decimal string.",
        examples=["9.94"],
    )
    shipment_id: str | None
    public_shipment_id: str | None


class Conflict(ApiModel):
    """A later event disagreed with the stored reading for the same device and time."""

    part: Literal["sensor", "location"]
    kept_ingest_event_id: EventId
    losing_ingest_event_id: EventId
    differences: dict[str, list[AnyJson]] = Field(
        description="Field name -> [kept value, losing value]. Decimals are exact strings.",
        examples=[{"temperature": ["10.08", "10.00"]}],
    )
    detected_at: str = Field(
        json_schema_extra={"format": "date-time"},
        pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$",
    )


class IngestionStatusResponse(ApiModel):
    """One received message and what the worker made of it.

    While `status` is `received`, `queued` or `processing`, the event is pending:
    `outcomes`, `sensor` and `location` are null, the error groups and `warnings` are
    empty, every `metadata` value is null and `conflicts` is empty.
    """

    ingest_event_id: EventId
    status: IngestionStatus
    received_at: Timestamp
    status_changed_at: Timestamp
    attempts: int = Field(ge=0, description="Processing attempts (claims) so far.")
    outcomes: Outcomes | None
    errors: ErrorGroups
    warnings: list[Issue]
    sensor: SensorRecord | None = Field(description="The stored PAXAFE sensor record.")
    location: LocationRecord | None = Field(description="The stored PAXAFE location record.")
    metadata: Metadata
    conflicts: list[Conflict]


# --- GET /health and errors ------------------------------------------------------


class HealthResponse(ApiModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable"]


class ErrorDetail(ApiModel):
    code: ErrorCode
    message: str


class ErrorResponse(ApiModel):
    """Every 4xx and 503 body."""

    error: ErrorDetail
    request_id: str | None = Field(
        description="Matches the `X-Request-ID` header and the API's log lines."
    )
