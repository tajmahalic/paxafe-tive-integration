"""`x-api-key` authentication. The key decides the account (ADR-018, ADR-019)."""

from __future__ import annotations

from fastapi import Request
from fastapi.security import APIKeyHeader

from app.api.responses import ApiError
from app.api.timing import timed_connection
from app.db import repo

API_KEY_HEADER = "x-api-key"
# For OpenAPI only (the Authorize button in Swagger). auto_error=False, so it never answers
# on its own: `authenticate` below is what checks the key and decides 401.
API_KEY_SCHEME = APIKeyHeader(
    name=API_KEY_HEADER,
    scheme_name="ApiKey",
    description="An API key issued for one account. The key decides the account.",
    auto_error=False,
)


def authenticate(request: Request) -> repo.ApiKey:
    """The active key sent with the request, or ApiError 401.

    Raises the database's own error if it is unreachable (the app turns that into 503).
    """
    key = request.headers.get(API_KEY_HEADER)
    if not key:
        raise ApiError(401, "missing_api_key", f"send an API key in the {API_KEY_HEADER} header")
    with timed_connection(request, "auth") as conn:
        found = repo.find_active_key(conn, key)
    if found is None:
        raise ApiError(401, "invalid_api_key", "the API key is unknown or revoked")
    request.state.key_prefix = found.key_prefix  # for the access log; never the key itself
    return found
