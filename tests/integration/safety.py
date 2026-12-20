"""Guards that keep integration tests on disposable local services.

Integration tests purge queues and write to the database. They must never reach real
AWS or a remote/production database, whatever `.env` or the shell environment says.
So they do NOT use the application's DATABASE_URL / SQS_QUEUE_URL / AWS credentials:

- Targets come only from TEST_DATABASE_URL / TEST_SQS_ENDPOINT_URL (local defaults).
- Every target must be a loopback host; the database must be `paxafe_test`.
- The database URL is checked as libpq will actually read it (psycopg's own parser),
  because query parameters such as `?host=` or `?hostaddr=` override the URL's host,
  and PGHOSTADDR / PGSERVICE in the environment can redirect a connection. After
  connecting, the server address and database actually used are checked again.
- AWS credentials are fixed dummy values, so boto3 can never fall back to real
  credentials from the environment or ~/.aws.
- Queue URLs are re-checked immediately before any destructive call.

Anything else raises UnsafeTestTarget before a client or connection is created.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit

from psycopg.conninfo import conninfo_to_dict

from app.config import Settings, load_settings

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TEST_DB = "paxafe_test"
TEST_QUEUE = "tive-ingest-test"
TEST_DLQ = "tive-ingest-test-dlq"
ELASTICMQ_ACCOUNT = "000000000000"

DEFAULT_TEST_DATABASE_URL = f"postgresql://paxafe:paxafe@localhost:5433/{TEST_DB}"
DEFAULT_TEST_SQS_ENDPOINT_URL = "http://localhost:9324"
DUMMY_AWS_KEY = "elasticmq-local"  # ElasticMQ accepts any credentials

# Connection parameters a test database URL may set. Anything else (host overrides,
# hostaddr, service, options, ...) is refused rather than reasoned about.
ALLOWED_DB_PARAMS = frozenset({"host", "port", "dbname", "user", "password"})
# libpq environment variables that apply even when the URL names a host and database.
REDIRECTING_PG_ENV = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1"})


class UnsafeTestTarget(RuntimeError):
    """An integration test was about to touch something that is not a local test service."""


def _host(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def check_database_url(url: str, environ: Mapping[str, str] | None = None) -> str:
    """Refuse any database URL whose *effective* target is not the local test database."""
    environ = os.environ if environ is None else environ
    parts = urlsplit(url)
    if parts.scheme not in ("postgresql", "postgres"):
        raise UnsafeTestTarget(f"test database URL must be postgresql://, got {parts.scheme!r}")
    if parts.query or parts.fragment:
        raise UnsafeTestTarget("test database URL must not have query parameters or a fragment")
    try:
        params = conninfo_to_dict(url)  # exactly how psycopg/libpq will read it
    except Exception as exc:  # psycopg raises ProgrammingError for unparsable conninfo
        raise UnsafeTestTarget(f"test database URL cannot be parsed: {exc}") from None
    extra = sorted(set(params) - ALLOWED_DB_PARAMS)
    if extra:
        raise UnsafeTestTarget(f"test database URL sets unsupported parameters: {extra}")
    host = params.get("host")
    if host not in LOOPBACK_HOSTS:  # also rejects no host, socket paths and host lists
        raise UnsafeTestTarget(f"test database host must be local, got {host!r}")
    if params.get("dbname") != TEST_DB:
        raise UnsafeTestTarget(f"test database must be {TEST_DB!r}, got {params.get('dbname')!r}")
    port = params.get("port", "")
    if port and not port.isdigit():
        raise UnsafeTestTarget(f"test database port must be a single number, got {port!r}")
    redirecting = [name for name in REDIRECTING_PG_ENV if environ.get(name)]
    if redirecting:
        raise UnsafeTestTarget(f"unset {redirecting}: they can redirect the test database")
    return url


def check_connected_database(server_address: str, dbname: str) -> None:
    """Re-check a live connection: the address libpq used and the database it opened."""
    if server_address not in LOOPBACK_ADDRESSES:
        raise UnsafeTestTarget(f"connected to non-local database server {server_address!r}")
    if dbname != TEST_DB:
        raise UnsafeTestTarget(f"connected to database {dbname!r}, expected {TEST_DB!r}")


def check_sqs_endpoint(url: str | None) -> str:
    if not url:
        raise UnsafeTestTarget("an explicit local SQS endpoint is required (would default to AWS)")
    parts = urlsplit(url)
    if parts.scheme != "http" or _host(url) not in LOOPBACK_HOSTS:
        raise UnsafeTestTarget(f"SQS endpoint must be http://<loopback>, got {url!r}")
    return url.rstrip("/")


def check_queue_url(queue_url: str, endpoint: str) -> str:
    """Re-check a queue URL (e.g. one returned by the server) before destructive calls."""
    if _host(queue_url) not in LOOPBACK_HOSTS:
        raise UnsafeTestTarget(f"queue URL is not local: {queue_url!r}")
    if urlsplit(queue_url).port != urlsplit(endpoint).port:
        raise UnsafeTestTarget(f"queue URL {queue_url!r} is not on endpoint {endpoint!r}")
    return queue_url


def integration_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Settings for integration tests, built only from validated local targets."""
    environ = os.environ if environ is None else environ
    database_url = check_database_url(
        environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL), environ
    )
    endpoint = check_sqs_endpoint(
        environ.get("TEST_SQS_ENDPOINT_URL", DEFAULT_TEST_SQS_ENDPOINT_URL)
    )
    base = f"{endpoint}/{ELASTICMQ_ACCOUNT}"
    # Explicit arguments take precedence over environment variables in pydantic-settings,
    # so a real DATABASE_URL / AWS_* in the environment cannot leak in.
    return load_settings(
        env_file=None,
        database_url=database_url,
        sqs_queue_url=f"{base}/{TEST_QUEUE}",
        sqs_dlq_url=f"{base}/{TEST_DLQ}",
        aws_endpoint_url=endpoint,
        aws_region="us-east-1",
        aws_access_key_id=DUMMY_AWS_KEY,
        aws_secret_access_key=DUMMY_AWS_KEY,
    )
