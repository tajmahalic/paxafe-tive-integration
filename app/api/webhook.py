"""POST /api/webhook/tive: authenticate, check the body, save it, then put its id on SQS.

The order matters (ARCHITECTURE §4, §8):

1. Authenticate the key (401). The account comes from the key, never the payload.
2. Read at most MAX_BODY_BYTES (413), parse as an exact JSON object (400), and check
   Postgres can store it (400).
3. T1: insert the raw payload as `received` and COMMIT. From here the event is safe.
4. Send the event id to SQS. If that fails, answer 202 `received`: the sweeper (Phase 4)
   enqueues it later. The sender must not resend.
5. T2: `received` -> `queued`, conditionally. If a worker already claimed the event this
   changes nothing, and the answer is still `queued`.

The webhook does not validate the payload's contents (ADR-020): that is the worker's job,
reported through GET /api/ingestions/{id}.
"""

from __future__ import annotations

import hashlib
import logging
import re
from contextlib import nullcontext
from time import monotonic
from typing import Any

import anyio
import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Request, Response, Security
from starlette.concurrency import run_in_threadpool

from app.api.auth import API_KEY_SCHEME, authenticate
from app.api.examples import TIVE_EXAMPLES
from app.api.models import ErrorResponse, WebhookResponse
from app.api.responses import ApiError, json_response
from app.api.timing import StageTimer, timed_connection, timer_for
from app.db import repo
from app.db.jsonb import exact_dumps
from app.messaging.sqs import message_body
from app.transform import PayloadDecodeError, loads

log = logging.getLogger(__name__)
router = APIRouter()

WEBHOOK_PATH = "/api/webhook/tive"
# Allow at most 2 s after the commit, and stop waiting by 8 s from handler entry.
# The sender has a 10 s deadline. Leave 2 s for transport and response handling.
QUEUE_WAIT_SECONDS = 2.0
POST_COMMIT_CUTOFF_SECONDS = 8.0
# Real Tive payloads nest 3 levels deep. Anything far deeper is refused before it can
# exhaust recursion in the parser or the JSON writer.
MAX_DEPTH = 64
# Postgres text cannot hold NUL, and jsonb refuses unpaired UTF-16 surrogates.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")

WEBHOOK_DESCRIPTION = """Saves the raw Tive payload, puts its id on the queue and answers
`202` at once. The payload's *contents* are not checked here: the worker validates and
transforms it afterwards, and reports the result through `GET /api/ingestions/{id}`
(`status_url`). A payload with bad readings is therefore still `202`; it ends `partial` or
`rejected`.

Checks, in this order: API key (`401`), size (`413`), JSON object (`400`), storable by
Postgres (`400`). The account always comes from the API key; an `AccountId` in the
payload that differs is rejected later by the worker.

Do not resend after a `202`, even one with status `received`: the event is already saved."""

# The webhook reads the raw body itself (exact numbers, size limit while streaming), so
# FastAPI does not parse it. The schema is documented by hand: any JSON object, with the
# fields the worker needs listed.
TIVE_REQUEST_BODY = {
    "required": True,
    "description": "A Tive webhook payload, sent as Tive sends it.",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "description": (
                    "Any JSON object is accepted and saved. The worker needs `DeviceId` "
                    "(15-digit IMEI), `DeviceName` and `EntryTimeEpoch`, and maps "
                    "`Temperature`, `Humidity`, `Light`, `Accelerometer`, `ProbeTemperature`, "
                    "`Location`, `Battery`, `Cellular`, `ShipmentId` and `PublicShipmentId`. "
                    "`AccountId` is optional; when present it must match the key's account."
                ),
                "additionalProperties": True,
            },
            "examples": {
                name: {"summary": f"Sample {number}: {summary}", "value": payload}
                for name, (number, summary, payload) in TIVE_EXAMPLES.items()
            },
        }
    },
}


@router.post(
    WEBHOOK_PATH,
    status_code=202,
    response_model=WebhookResponse,
    dependencies=[Security(API_KEY_SCHEME)],
    summary="Receive one Tive webhook delivery",
    description=WEBHOOK_DESCRIPTION,
    responses={
        202: {"description": "Saved. Processing is asynchronous: poll `status_url`."},
        400: {
            "model": ErrorResponse,
            "description": (
                "The body is not a JSON object Postgres can store (`invalid_json`, "
                "`not_an_object`, `too_deep`, `unstorable_text`, `number_out_of_range`). "
                "Nothing is saved."
            ),
        },
        401: {"model": ErrorResponse, "description": "Missing, unknown or revoked API key."},
        413: {"model": ErrorResponse, "description": "The body exceeds the size limit."},
        503: {
            "model": ErrorResponse,
            "description": "The database is unavailable. Nothing is saved; retry.",
        },
    },
    openapi_extra={"requestBody": TIVE_REQUEST_BODY},
)
async def receive_tive_webhook(request: Request) -> Response:
    started = monotonic()
    timer = request.state.timings = StageTimer()
    key = await run_in_threadpool(timer.in_thread("auth", authenticate, request))
    with timer.stage("read_body"):
        body = await _read_body(request, request.app.state.settings.max_body_bytes)
    with timer.stage("parse_check_hash"):
        payload = _parse_object(body)
        _check_storable(payload)
        digest = hashlib.sha256(exact_dumps(payload, sort_keys=True).encode()).digest()

    # T1, committed
    event = await run_in_threadpool(timer.in_thread("t1", _save, request, key, payload, digest))
    sent = await _enqueue_within_budget(request, event, started)
    status = "queued" if sent else "received"
    log.info(
        "webhook accepted",
        extra={
            "fields": {
                "ingest_event_id": str(event.id),
                "status": status,
                "timings_ms": timer.snapshot(),
            }
        },
    )
    body_out = {
        "ingest_event_id": str(event.id),
        "status": status,
        "status_url": f"/api/ingestions/{event.id}",
    }
    return json_response(body_out, 202)


async def _read_body(request: Request, limit: int) -> bytes:
    """The body, or ApiError 413 once it is known to exceed `limit` (checked while
    streaming, so a huge or chunked body is never held in memory)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large(limit)
        chunks.append(chunk)
    return b"".join(chunks)


def _too_large(limit: int) -> ApiError:
    return ApiError(413, "body_too_large", f"the body must be at most {limit} bytes")


def _parse_object(body: bytes) -> dict[str, Any]:
    try:
        payload = loads(body)
    except PayloadDecodeError as exc:
        raise ApiError(400, "invalid_json", f"the body is not valid JSON: {exc}") from None
    except RecursionError:
        raise ApiError(400, "too_deep", f"JSON nests deeper than {MAX_DEPTH} levels") from None
    if not isinstance(payload, dict):
        raise ApiError(400, "not_an_object", "the body must be a JSON object")
    return payload


def _check_storable(payload: dict[str, Any]) -> None:
    """ApiError 400 for what Postgres jsonb cannot hold: NUL or unpaired surrogates in
    text, or nesting deeper than MAX_DEPTH. Numbers beyond Postgres's numeric range are
    caught at insert time (`_save`), where Postgres itself decides."""
    stack: list[tuple[Any, int]] = [(payload, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise ApiError(400, "too_deep", f"JSON nests deeper than {MAX_DEPTH} levels")
        if isinstance(value, dict):
            for key, item in value.items():
                _check_text(key)
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str):
            _check_text(value)


def _check_text(text: str) -> None:
    if _UNSTORABLE_TEXT.search(text):
        raise ApiError(
            400,
            "unstorable_text",
            "text contains a NUL character or an unpaired surrogate, which cannot be stored",
        )


def _save(request: Request, key: repo.ApiKey, payload: dict, digest: bytes) -> repo.NewEvent:
    """T1. The `with` block commits on success and rolls back on error."""
    try:
        with timed_connection(request, "t1") as conn:
            return repo.insert_event(conn, key, payload, digest)
    except psycopg.errors.NumericValueOutOfRange:
        raise ApiError(
            400, "number_out_of_range", "a number is too large or too small to be stored"
        ) from None


async def _enqueue_within_budget(request: Request, event: repo.NewEvent, started: float) -> bool:
    remaining = min(QUEUE_WAIT_SECONDS, started + POST_COMMIT_CUTOFF_SECONDS - monotonic())
    if remaining > 0:
        # Socket timeouts apply to individual I/O operations. Bound the request's
        # wait independently, including thread acquisition and SDK overhead.
        with anyio.move_on_after(remaining):
            sent = await anyio.to_thread.run_sync(
                _threaded(request, "sqs", _publish, event), abandon_on_cancel=True
            )
            if sent:
                await anyio.to_thread.run_sync(
                    _threaded(request, "t2", _confirm_queued, event), abandon_on_cancel=True
                )
            return sent
    # boto3 may finish after we stop waiting. SQS delivery can be duplicated,
    # and Phase 4's worker/sweeper must handle that by ingestion ID.
    log.warning(
        "enqueue budget exhausted; returning received",
        extra={"fields": {"ingest_event_id": str(event.id)}},
    )
    return False


def _threaded(request: Request, name: str, fn, event: repo.NewEvent):
    """`fn(request, event)` for a worker thread, timing its wait for a thread if the
    request carries a timer."""
    timer = timer_for(request)
    if timer is None:
        return lambda: fn(request, event)
    return timer.in_thread(name, fn, request, event)


def _publish(request: Request, event: repo.NewEvent) -> bool:
    """Send the id to SQS. False (logged) if the queue is unreachable or refuses it."""
    state = request.app.state
    timer = timer_for(request)
    try:
        with timer.stage("sqs_publish") if timer else nullcontext():
            state.sqs.send_message(
                QueueUrl=state.settings.sqs_queue_url, MessageBody=message_body(event.id)
            )
    except (BotoCoreError, ClientError) as exc:
        log.warning(
            "enqueue failed; the event stays received for the sweeper",
            extra={"fields": {"ingest_event_id": str(event.id), "error": type(exc).__name__}},
        )
        return False
    return True


def _confirm_queued(request: Request, event: repo.NewEvent) -> None:
    """T2. Changes nothing if a worker has already claimed the event, and a database
    error here is only logged: the message is on the queue, so the worker will find it."""
    try:
        with timed_connection(request, "t2") as conn:
            moved = repo.mark_queued(conn, event.id)
    except (psycopg.Error, OSError) as exc:
        log.warning(
            "enqueue confirmed but marking it queued failed",
            extra={"fields": {"ingest_event_id": str(event.id), "error": type(exc).__name__}},
        )
        return
    if not moved:
        log.info(
            "event already moved on before it was marked queued",
            extra={"fields": {"ingest_event_id": str(event.id)}},
        )
