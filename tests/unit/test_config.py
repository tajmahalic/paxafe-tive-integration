"""Configuration loading: required vars, defaults, validation and error messages."""

from __future__ import annotations

import pytest

from app.config import ConfigError, Settings, load_settings

ENV_VARS = [
    "DATABASE_URL",
    "SQS_QUEUE_URL",
    "SQS_DLQ_URL",
    "AWS_REGION",
    "AWS_ENDPOINT_URL",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "MAX_BODY_BYTES",
    "SQS_MAX_RECEIVES",
    "LOG_LEVEL",
]

VALID = {
    "DATABASE_URL": "postgresql://u:p@localhost:5433/db",
    "SQS_QUEUE_URL": "http://localhost:9324/000000000000/tive-ingest",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate every test from the developer's shell environment."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _set(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_loads_required_values_and_defaults(monkeypatch):
    _set(monkeypatch, VALID)
    settings = load_settings(env_file=None)
    assert isinstance(settings, Settings)
    assert settings.database_url == VALID["DATABASE_URL"]
    assert settings.sqs_queue_url == VALID["SQS_QUEUE_URL"]
    assert settings.aws_region == "us-east-1"
    assert settings.aws_endpoint_url is None
    assert settings.max_body_bytes == 65_536
    assert settings.sqs_max_receives == 5
    assert settings.log_level == "INFO"


def test_missing_required_values_are_all_named(monkeypatch):
    with pytest.raises(ConfigError) as exc:
        load_settings(env_file=None)
    message = str(exc.value)
    assert "DATABASE_URL: required but not set" in message
    assert "SQS_QUEUE_URL: required but not set" in message
    assert ".env.example" in message


def test_one_missing_value_names_only_that_value(monkeypatch):
    _set(monkeypatch, {"DATABASE_URL": VALID["DATABASE_URL"]})
    with pytest.raises(ConfigError) as exc:
        load_settings(env_file=None)
    assert "SQS_QUEUE_URL" in str(exc.value)
    assert "DATABASE_URL" not in str(exc.value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DATABASE_URL", "mysql://u:p@localhost/db"),
        ("DATABASE_URL", "postgresql:///db"),  # no host
        ("DATABASE_URL", "postgresql://u:p@localhost:5433"),  # no database
        ("DATABASE_URL", "postgresql://u:p@localhost:notaport/db"),
        ("SQS_QUEUE_URL", "tive-ingest"),
        ("SQS_QUEUE_URL", "http://localhost:9324"),  # no account/queue path
        ("SQS_QUEUE_URL", "http://localhost:9324/tive-ingest"),  # missing account id
        ("SQS_QUEUE_URL", "ftp://localhost:9324/000000000000/tive-ingest"),
        ("SQS_DLQ_URL", "https:///000000000000/dlq"),  # no host
        ("AWS_ENDPOINT_URL", "localhost:9324"),
        ("AWS_ENDPOINT_URL", "http://localhost:9324/000000000000/tive-ingest"),  # a queue URL
        ("MAX_BODY_BYTES", "0"),
        ("MAX_BODY_BYTES", "lots"),
        ("SQS_MAX_RECEIVES", "0"),
        ("LOG_LEVEL", "VERBOSE"),
    ],
)
def test_invalid_values_are_rejected_with_the_variable_name(monkeypatch, name, value):
    _set(monkeypatch, {**VALID, name: value})
    with pytest.raises(ConfigError) as exc:
        load_settings(env_file=None)
    assert name in str(exc.value)


def test_real_aws_queue_url_accepted(monkeypatch):
    url = "https://sqs.us-east-1.amazonaws.com/123456789012/tive-ingest"
    _set(monkeypatch, {**VALID, "SQS_QUEUE_URL": url, "SQS_DLQ_URL": url + "-dlq"})
    settings = load_settings(env_file=None)
    assert settings.sqs_queue_url == url
    assert settings.aws_endpoint_url is None


def test_secrets_are_not_exposed_in_repr(monkeypatch):
    _set(monkeypatch, {**VALID, "AWS_SECRET_ACCESS_KEY": "super-secret-value"})
    settings = load_settings(env_file=None)
    assert "super-secret-value" not in repr(settings)
    assert settings.aws_secret_access_key.get_secret_value() == "super-secret-value"


def test_env_file_is_read(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=postgresql://from-file@localhost/db\n"
        "SQS_QUEUE_URL=http://localhost:9324/000000000000/q\n"
        "SQS_MAX_RECEIVES=7\n"
    )
    settings = load_settings(env_file=str(env_file))
    assert settings.database_url == "postgresql://from-file@localhost/db"
    assert settings.sqs_max_receives == 7


def test_environment_overrides_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URL=postgresql://file/db\nSQS_QUEUE_URL=http://localhost:9324/000000000000/q\n"
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://env/db")
    assert load_settings(env_file=str(env_file)).database_url == "postgresql://env/db"


def test_env_example_is_complete_and_valid(monkeypatch):
    """.env.example must load cleanly and document every setting."""
    from pathlib import Path

    example = Path(__file__).resolve().parents[2] / ".env.example"
    settings = load_settings(env_file=str(example))
    assert settings.aws_endpoint_url == "http://localhost:9324"
    documented = {
        line.split("=", 1)[0].strip()
        for line in example.read_text().splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert documented == {name.upper() for name in Settings.model_fields}
