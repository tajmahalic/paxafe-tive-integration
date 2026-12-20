"""Typed contracts for every HTTP response body the Integration API sends.

The endpoints build these models and write them with the exact JSON writer
(`app.api.responses.json_model`), so the models are the runtime contract, not just
documentation. Two rules keep the wire format exactly what it was before the models:

- Numbers stay exact. `model_dump()` (Python mode) keeps Decimals, and `exact_dumps`
  writes them as the numbers they are. Pydantic's JSON mode is never used for a body: it
  would write the px records' Decimals as floats (0.990 -> 0.99).
- Identifiers and timestamps are typed (UUID, datetime) for validation and for the
  OpenAPI `format`, but serialize to the same strings as before.

The sensor and location records are the transformer's own `SensorRecord` and
`LocationRecord`, so Swagger shows the PAXAFE schemas, and a stored record that no
longer matches them fails loudly instead of reaching a client.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, WithJsonSchema

from app.transform.models import LocationRecord, SensorRecord


def iso_utc(value: datetime) -> str:
    """UTC with a `Z` suffix; microseconds only when non-zero (Python's isoformat)."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


EventId = Annotated[
    UUID,
    PlainSerializer(str, return_type=str),
    WithJsonSchema({"type": "string", "format": "uuid"}),
]
# Any JSON value, passed through untouched so a Decimal stays exact. Pydantic's JsonValue
# would refuse Decimal, and coercing it would lose digits.
ExactJson = Annotated[Any, WithJsonSchema({"description": "Any JSON value."})]
Timestamp = Annotated[
    datetime,
    PlainSerializer(iso_utc, return_type=str),
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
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
    """Closed: a field the contract does not name is an error, not a silent addition."""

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
    raw: ExactJson = Field(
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
    differences: dict[str, list[ExactJson]] = Field(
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


# --- reading stored records back --------------------------------------------------


def exact_numbers(record: Any, model: type[BaseModel]) -> Any:
    """A stored px record with each whole number in a Decimal field made a Decimal again.

    Postgres jsonb keeps numbers exactly but writes `Decimal("40")` back as `40`, which the
    strict transform models reject. Only `int`s in fields the model declares as Decimal are
    changed; everything else is validated strictly as it is.
    """
    if not isinstance(record, dict):
        return record
    fixed = dict(record)
    for name, info in model.model_fields.items():
        value = fixed.get(name)
        kinds = _types(info.annotation)
        if Decimal in kinds and isinstance(value, int) and not isinstance(value, bool):
            fixed[name] = Decimal(value)
        else:
            models = [t for t in kinds if isinstance(t, type) and issubclass(t, BaseModel)]
            nested = models[0] if models else None
            if nested is not None:
                fixed[name] = exact_numbers(value, nested)
    return fixed


def _types(annotation: Any) -> tuple[Any, ...]:
    if get_origin(annotation) in (Union, UnionType):
        return tuple(t for arg in get_args(annotation) for t in _types(arg))
    if get_origin(annotation) is Annotated:
        return _types(get_args(annotation)[0])
    return (annotation,)
