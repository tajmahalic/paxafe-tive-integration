"""The Integration API's FastAPI app.

Run with `make api` (uvicorn --factory app.api.main:create_app). Everything the
endpoints share (settings, the Postgres pool, the SQS client) lives on `app.state`,
created in `lifespan`. The pool opens without waiting, so the API starts even while
Postgres is down; requests then answer 503 until it is back.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from psycopg_pool import ConnectionPool

from app.api import status, webhook
from app.api.responses import ApiError, error_response, json_response
from app.config import Settings, get_settings
from app.logs import configure_logging, request_id
from app.messaging.sqs import make_sqs_client

log = logging.getLogger("app.api")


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

    app = FastAPI(title="PAXAFE Tive Integration API", lifespan=lifespan)
    app.include_router(webhook.router)
    app.include_router(status.router)

    @app.get("/health")
    def health(request: Request) -> Response:
        """Up if Postgres answers. SQS is not checked: with the queue down the webhook still
        accepts (202 `received`), so the API is still doing its job."""
        try:
            with request.app.state.pool.connection() as conn:
                conn.execute("SELECT 1")
        except (psycopg.Error, OSError):
            return json_response({"status": "unavailable", "database": "unreachable"}, 503)
        return json_response({"status": "ok", "database": "ok"})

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
