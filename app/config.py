"""Application settings, loaded from environment variables and an optional `.env` file.

All configuration goes through `load_settings()`. Invalid or missing values fail fast
with a `ConfigError` that names every problem at once, so a misconfigured deploy
fails at startup rather than on the first request.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(RuntimeError):
    """Raised when configuration is missing or invalid."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Required
    database_url: str
    sqs_queue_url: str

    # Optional
    sqs_dlq_url: str | None = None  # used for health/ops reporting, not by processing
    aws_region: str = "us-east-1"
    aws_endpoint_url: str | None = None  # set locally (ElasticMQ); unset in production
    aws_access_key_id: SecretStr | None = None
    aws_secret_access_key: SecretStr | None = None

    max_body_bytes: int = Field(default=65_536, gt=0)
    # Must equal the queue's redrive maxReceiveCount; an integration test checks they agree.
    sqs_max_receives: int = Field(default=5, ge=1)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # How long a request waits for a database connection before answering 503.
    db_timeout_seconds: float = Field(default=5.0, gt=0)
    # Connect/read timeout for one SQS call. A slow or absent queue must not hold up the
    # webhook: on failure the event stays `received` and the sweeper enqueues it.
    sqs_timeout_seconds: float = Field(default=3.0, gt=0)

    @field_validator("database_url")
    @classmethod
    def _postgres_url(cls, value: str) -> str:
        parts = _split(value)
        if parts.scheme not in ("postgresql", "postgres"):
            raise ValueError("must be a postgresql:// URL")
        if not parts.hostname:
            raise ValueError("must include a host")
        if not parts.path.strip("/"):
            raise ValueError("must include a database name")
        return value

    @field_validator("sqs_queue_url", "sqs_dlq_url")
    @classmethod
    def _queue_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = _http_parts(value)
        # https://sqs.<region>.amazonaws.com/<account>/<queue>
        if len([p for p in parts.path.split("/") if p]) != 2:
            raise ValueError("must look like <endpoint>/<account-id>/<queue-name>")
        return value

    @field_validator("aws_endpoint_url")
    @classmethod
    def _endpoint_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if _http_parts(value).path.strip("/"):
            raise ValueError("must be a bare endpoint with no path")
        return value


def _split(value: str):
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError as exc:
        raise ValueError(f"is not a valid URL ({exc})") from None
    return parts


def _http_parts(value: str):
    parts = _split(value)
    if parts.scheme not in ("http", "https"):
        raise ValueError("must be an http(s):// URL")
    if not parts.hostname:
        raise ValueError("must include a host")
    return parts


def load_settings(env_file: str | None = ".env", **overrides: object) -> Settings:
    """Build settings from the environment (plus `env_file`), with explicit overrides.

    Pass `env_file=None` to ignore any `.env` file (tests do this).
    """
    try:
        return Settings(_env_file=env_file, **overrides)  # type: ignore[call-arg]
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            name = str(error["loc"][0]).upper() if error["loc"] else "<settings>"
            if error["type"] == "missing":
                problems.append(f"{name}: required but not set")
            else:
                problems.append(f"{name}: {error['msg']}")
        message = "Invalid configuration:\n  - " + "\n  - ".join(problems)
        raise ConfigError(message + "\nSee .env.example for every setting.") from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, loaded once."""
    return load_settings()
