"""JSON responses written with the exact encoder, so Decimals go out as exact numbers.

FastAPI's default encoder turns Decimal into float; we never want that.
"""

from __future__ import annotations

from typing import Any

from fastapi import Response

from app.db.jsonb import exact_dumps
from app.logs import request_id


def json_response(body: Any, status_code: int = 200) -> Response:
    return Response(exact_dumps(body), status_code=status_code, media_type="application/json")


def error_response(status_code: int, code: str, message: str) -> Response:
    """Every 4xx/5xx body: {"error": {"code", "message"}, "request_id"}."""
    body = {"error": {"code": code, "message": message}, "request_id": request_id.get()}
    return json_response(body, status_code)


class ApiError(Exception):
    """Raised by endpoints and dependencies; turned into `error_response` by the app."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
