"""Integration-test settings and clients.

All targets come from tests/integration/safety.py, which only allows local services
(the `paxafe_test` database and ElasticMQ). Tests fail loudly if services are down.
"""

from __future__ import annotations

import psycopg
import psycopg.sql
import pytest
from psycopg_pool import ConnectionPool

from app.config import Settings
from app.messaging.sqs import make_sqs_client
from tests.integration.safety import (
    TEST_DLQ,
    TEST_QUEUE,
    UnsafeTestTarget,
    check_connected_database,
    check_queue_url,
    check_sqs_endpoint,
    integration_settings,
)

HINT = "Local services are not reachable. Run `make up` first."


@pytest.fixture(scope="session")
def settings() -> Settings:
    try:
        return integration_settings()
    except UnsafeTestTarget as exc:
        pytest.exit(f"Refusing to run integration tests: {exc}", returncode=4)


@pytest.fixture(scope="session")
def test_database_url(settings: Settings) -> str:
    try:
        with psycopg.connect(settings.database_url, connect_timeout=3) as conn:
            # Belt and braces: check where libpq actually connected, not just the URL.
            check_connected_database(conn.info.hostaddr, conn.info.dbname)
    except psycopg.OperationalError as exc:
        pytest.fail(f"{HINT}\n{exc}")
    except UnsafeTestTarget as exc:
        pytest.exit(f"Refusing to run integration tests: {exc}", returncode=4)
    return settings.database_url


@pytest.fixture(scope="session")
def pool(test_database_url: str):
    with ConnectionPool(test_database_url, min_size=1, max_size=4, open=True, timeout=5) as p:
        yield p


@pytest.fixture(scope="session")
def sqs(settings: Settings):
    client = make_sqs_client(settings)
    # Belt and braces: check the endpoint boto3 actually resolved, not just our input.
    check_sqs_endpoint(client.meta.endpoint_url)
    try:
        client.list_queues()
    except Exception as exc:
        pytest.fail(f"{HINT}\n{exc}")
    return client


@pytest.fixture()
def test_queues(sqs, settings: Settings):
    """URLs of the test queue and its DLQ, purged before and after each test."""
    endpoint = settings.aws_endpoint_url
    urls = {
        "queue": check_queue_url(sqs.get_queue_url(QueueName=TEST_QUEUE)["QueueUrl"], endpoint),
        "dlq": check_queue_url(sqs.get_queue_url(QueueName=TEST_DLQ)["QueueUrl"], endpoint),
    }
    for url in urls.values():
        sqs.purge_queue(QueueUrl=url)
    yield urls
    for url in urls.values():
        sqs.purge_queue(QueueUrl=url)


# --- Database schema (Phase 2) -----------------------------------------------

TABLES = (
    "reading_conflicts",
    "sensor_readings",
    "location_readings",
    "ingest_events",
    "api_keys",
    "accounts",
)


@pytest.fixture(scope="session")
def migrated_url(test_database_url: str) -> str:
    """The test database, emptied and migrated once per run (it is checked to be paxafe_test)."""
    from app.db.migrations import apply_migrations

    with psycopg.connect(test_database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        apply_migrations(conn)
    return test_database_url


@pytest.fixture()
def db(migrated_url: str):
    """An autocommit connection to the migrated test database; tables are emptied afterwards."""
    with psycopg.connect(migrated_url, autocommit=True) as conn:
        yield conn
        names = psycopg.sql.SQL(", ").join(map(psycopg.sql.Identifier, TABLES))
        conn.execute(psycopg.sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(names))
