"""Regression tests for the guard that keeps integration tests off real infrastructure."""

from __future__ import annotations

import pytest

from app.messaging.sqs import make_sqs_client
from tests.integration.safety import (
    DUMMY_AWS_KEY,
    UnsafeTestTarget,
    check_connected_database,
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
    assert check_database_url(url, environ={}) == url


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
        check_database_url(url, environ={})


# libpq reads URL query parameters and they override the host/path parts, so a URL that
# *looks* local can connect somewhere else. Each of these parses (via psycopg) to a
# non-local or non-test target, or to parameters we refuse to reason about.
@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@localhost:5433/paxafe_test?host=prod.example.com",
        "postgresql://u:p@localhost:5433/paxafe_test?dbname=paxafe",
        "postgresql://u:p@localhost:5433/paxafe_test?hostaddr=10.0.0.5",
        "postgresql://u:p@localhost:5433/paxafe_test?service=prod",
        "postgresql://u:p@localhost:5433/paxafe_test?sslmode=disable",  # harmless, still refused
        "postgresql://u:p@localhost:5433/paxafe_test#frag",
        "postgresql://u@localhost,prod.example.com:5433/paxafe_test",  # host list
        "postgresql:///paxafe_test",  # no host: libpq would fall back to PGHOST
        "postgresql://u@%2Ftmp/paxafe_test",  # unix socket path, not a loopback host
        "postgresql://u:p@localhost:5433,5434/paxafe_test",  # port list
    ],
)
def test_effective_connection_parameters_must_be_local(url):
    with pytest.raises(UnsafeTestTarget):
        check_database_url(url, environ={})


def test_override_rejected_even_though_url_host_and_path_look_local():
    from psycopg.conninfo import conninfo_to_dict

    url = "postgresql://u:p@localhost:5433/paxafe_test?host=prod.example.com&dbname=prod"
    # Show the bypass is real: libpq would connect to prod, not localhost/paxafe_test.
    assert conninfo_to_dict(url)["host"] == "prod.example.com"
    assert conninfo_to_dict(url)["dbname"] == "prod"
    with pytest.raises(UnsafeTestTarget):
        check_database_url(url, environ={})


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_redirecting_libpq_environment_rejected(name):
    url = "postgresql://u:p@localhost:5433/paxafe_test"
    assert check_database_url(url, environ={}) == url
    with pytest.raises(UnsafeTestTarget):
        check_database_url(url, environ={name: "10.0.0.5"})
    with pytest.raises(UnsafeTestTarget):
        integration_settings(environ={name: "10.0.0.5"})


@pytest.mark.parametrize(
    ("address", "dbname"),
    [("10.0.0.5", "paxafe_test"), ("", "paxafe_test"), ("127.0.0.1", "paxafe")],
)
def test_connected_database_must_be_local_test_db(address, dbname):
    with pytest.raises(UnsafeTestTarget):
        check_connected_database(address, dbname)


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_connected_local_test_db_accepted(address):
    check_connected_database(address, "paxafe_test")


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
