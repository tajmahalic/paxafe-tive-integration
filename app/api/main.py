"""The Integration API's FastAPI app.

Run with `make api` (uvicorn --factory app.api.main:create_app). Everything the
endpoints share (settings, the Postgres pool, the SQS client) lives on `app.state`,
created in `lifespan`. The pool opens without waiting, so the API starts even while
Postgres is down; requests then answer 503 until it is back.
"""

from __future__ import annotations

import copy
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from psycopg_pool import ConnectionPool

from app.api import status, webhook
from app.api.models import HealthResponse
from app.api.responses import ApiError, error_response, json_model
from app.config import Settings, get_settings
from app.logs import configure_logging, request_id
from app.messaging.sqs import make_sqs_client

log = logging.getLogger("app.api")

API_DESCRIPTION = """Receives Tive tracker webhooks and turns them into PAXAFE sensor and
location records.

**Flow.** `POST /api/webhook/tive` saves the raw payload and answers `202` with an
`ingest_event_id` and a `status_url`. A worker then validates and transforms the payload
asynchronously. Poll `GET /api/ingestions/{id}` until `status` is terminal (`processed`,
`partial`, `duplicate`, `conflict`, `rejected` or `failed`) to see the stored records,
per-record outcomes, validation errors, warnings and conflicts.

**Authentication.** Send an API key in the `x-api-key` header (use **Authorize** above).
The key decides the account; other accounts' events are invisible (`404`).

**Numbers** are exact JSON numbers (`10.08`, never `10.0799999`). Errors are
`{"error": {"code", "message"}, "request_id"}`; `request_id` matches the `X-Request-ID`
response header."""


def openapi_schema(app: FastAPI) -> dict:
    """FastAPI's schema with two corrections:

    - no default `422` responses: a malformed request is answered `400 bad_request` by our
      own handler, so `422` is never sent;
    - the webhook's request body as written: FastAPI drops `null` values from hand-written
      fragments, and the Tive examples need theirs (`"Celsius": null`)."""
    if app.openapi_schema is None:
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        for path in schema["paths"].values():
            for operation in path.values():
                operation.get("responses", {}).pop("422", None)
        operation = schema["paths"][webhook.WEBHOOK_PATH]["post"]
        operation["requestBody"] = copy.deepcopy(webhook.TIVE_REQUEST_BODY)
        for unused in ("HTTPValidationError", "ValidationError"):
            schema.get("components", {}).get("schemas", {}).pop(unused, None)
        app.openapi_schema = schema
    return app.openapi_schema


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            timeout=settings.db_timeout_seconds,
            kwargs={"connect_timeout": max(1, math.ceil(settings.db_timeout_seconds))},
            check=ConnectionPool.check_connection,
            open=False,
        )
        pool.open(wait=False)
        app.state.settings = settings
        app.state.pool = pool
        app.state.sqs = make_sqs_client(settings, total_attempts=1)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(
        title="PAXAFE Tive Integration API",
        description=API_DESCRIPTION,
        version="1.0.0",
        lifespan=lifespan,
    )
    app.openapi = lambda: openapi_schema(app)
    app.include_router(webhook.router)
    app.include_router(status.router)

    @app.get(
        "/health",
        response_model=HealthResponse,
        summary="Is the API able to save webhooks?",
        responses={503: {"model": HealthResponse, "description": "Postgres is unreachable."}},
    )
    def health(request: Request) -> Response:
        """Up if Postgres answers. SQS is not checked: with the queue down the webhook still
        accepts (202 `received`), so the API is still doing its job."""
        try:
            with request.app.state.pool.connection() as conn:
                conn.execute("SELECT 1")
        except (psycopg.Error, OSError):
            return json_model(HealthResponse(status="unavailable", database="unreachable"), 503)
        return json_model(HealthResponse(status="ok", database="ok"))

    @app.middleware("http")
    async def request_ids(request: Request, call_next) -> Response:
        rid = uuid.uuid4().hex
        token = request_id.set(rid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            request_id.reset(token)
        response.headers["X-Request-ID"] = rid
        log.info(
            "request",
            extra={
                "fields": {
                    "request_id": rid,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "key_prefix": getattr(request.state, "key_prefix", None),
                }
            },
        )
        return response

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> Response:
        return error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(psycopg.OperationalError)
    async def database_unavailable(_: Request, exc: psycopg.OperationalError) -> Response:
        # PoolTimeout is an OperationalError too: no connection within db_timeout_seconds.
        log.warning("database unavailable", extra={"fields": {"error": type(exc).__name__}})
        return error_response(503, "database_unavailable", "the database is unavailable; retry")

    @app.exception_handler(RequestValidationError)
    async def bad_request(_: Request, exc: RequestValidationError) -> Response:
        return error_response(400, "bad_request", "the request is malformed")

    return app
