"""Regression tests for the guard that keeps integration tests off real infrastructure."""

from __future__ import annotations

import pytest

from app.messaging.sqs import make_sqs_client
from tests.integration.safety import (
    DUMMY_AWS_KEY,
    UnsafeTestTarget,
    check_database_url,
    check_queue_url,
    check_sqs_endpoint,
    integration_settings,
)


def test_defaults_are_local_and_use_dummy_credentials():
    settings = integration_settings(environ={})
    assert settings.database_url.endswith("@localhost:5433/paxafe_test")
    assert settings.aws_endpoint_url == "http://localhost:9324"
    assert settings.sqs_queue_url.endswith("/tive-ingest-test")
    assert settings.aws_access_key_id.get_secret_value() == DUMMY_AWS_KEY
    assert settings.aws_secret_access_key.get_secret_value() == DUMMY_AWS_KEY


def test_real_app_settings_in_environment_are_ignored(monkeypatch):
    """A production-looking shell environment must not leak into integration tests."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@prod.db.render.com:5432/paxafe")
    monkeypatch.setenv("SQS_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123456789012/tive")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://sqs.us-east-1.amazonaws.com")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAREALKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-secret")
    settings = integration_settings()
    assert "render.com" not in settings.database_url
    assert settings.aws_endpoint_url == "http://localhost:9324"
    assert "amazonaws" not in settings.sqs_queue_url
    assert settings.aws_access_key_id.get_secret_value() == DUMMY_AWS_KEY
    # boto3 also reads AWS_ENDPOINT_URL / AWS_* itself; the explicit values must win.
    client = make_sqs_client(settings)
    assert client.meta.endpoint_url == "http://localhost:9324"
    assert client._request_signer._credentials.access_key == DUMMY_AWS_KEY


def test_sqs_client_resolves_to_local_endpoint():
    client = make_sqs_client(integration_settings(environ={}))
    assert client.meta.endpoint_url == "http://localhost:9324"
    creds = client._request_signer._credentials  # what boto3 will actually sign with
    assert creds.access_key == DUMMY_AWS_KEY


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@localhost:5433/paxafe_test",
        "postgresql://u:p@127.0.0.1:5433/paxafe_test",
        "postgres://u:p@[::1]:5433/paxafe_test",
    ],
)
def test_local_test_database_accepted(url):
    assert check_database_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@dpg-abc.oregon-postgres.render.com/paxafe_test",  # remote host
        "postgresql://u:p@mydb.abc.us-east-1.rds.amazonaws.com/paxafe_test",
        "postgresql://u:p@localhost.evil.example/paxafe_test",  # lookalike host
        "postgresql://u:p@localhost:5433/paxafe",  # dev database
        "postgresql://u:p@localhost:5433/",  # no database
        "mysql://u:p@localhost:5433/paxafe_test",
    ],
)
def test_unsafe_database_rejected(url):
    with pytest.raises(UnsafeTestTarget):
        check_database_url(url)


@pytest.mark.parametrize(
    "url",
    [
        None,  # boto3 would default to real AWS
        "",
        "https://sqs.us-east-1.amazonaws.com",
        "http://sqs.us-east-1.amazonaws.com",
        "http://localhost@sqs.us-east-1.amazonaws.com",  # userinfo trick
        "http://10.0.0.5:9324",
    ],
)
def test_unsafe_sqs_endpoint_rejected(url):
    with pytest.raises(UnsafeTestTarget):
        check_sqs_endpoint(url)


def test_remote_overrides_rejected_before_any_client_exists():
    with pytest.raises(UnsafeTestTarget):
        integration_settings(environ={"TEST_DATABASE_URL": "postgresql://u:p@prod/paxafe_test"})
    with pytest.raises(UnsafeTestTarget):
        integration_settings(environ={"TEST_SQS_ENDPOINT_URL": "https://sqs.amazonaws.com"})


@pytest.mark.parametrize(
    "queue_url",
    [
        "https://sqs.us-east-1.amazonaws.com/123456789012/tive-ingest-test",
        "http://localhost:9999/000000000000/tive-ingest-test",  # different local service
    ],
)
def test_queue_url_must_be_on_the_local_endpoint(queue_url):
    with pytest.raises(UnsafeTestTarget):
        check_queue_url(queue_url, "http://localhost:9324")


def test_local_queue_url_accepted():
    url = "http://localhost:9324/000000000000/tive-ingest-test"
    assert check_queue_url(url, "http://localhost:9324") == url
