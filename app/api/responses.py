"""JSON responses written with the exact encoder, so Decimals go out as exact numbers.

FastAPI's default encoder turns Decimal into float; we never want that. Bodies are typed
models (app/api/models.py) dumped in Python mode, which keeps Decimals, and then written
by `exact_dumps`.
"""

from __future__ import annotations

from typing import Any

from fastapi import Response
from pydantic import BaseModel

from app.api.models import ErrorDetail, ErrorResponse
from app.db.jsonb import exact_dumps
from app.logs import request_id


def json_response(body: Any, status_code: int = 200) -> Response:
    return Response(exact_dumps(body), status_code=status_code, media_type="application/json")


def json_model(model: BaseModel, status_code: int = 200) -> Response:
    """A typed body. Python-mode `model_dump` keeps Decimals; JSON mode would make floats."""
    return json_response(model.model_dump(), status_code)


def error_response(status_code: int, code: str, message: str) -> Response:
    """Every 4xx/5xx body: {"error": {"code", "message"}, "request_id"}."""
    body = ErrorResponse(error=ErrorDetail(code=code, message=message), request_id=request_id.get())
    return json_model(body, status_code)


class ApiError(Exception):
    """Raised by endpoints and dependencies; turned into `error_response` by the app."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
