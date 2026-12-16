"""Postgres is reachable, is version 16, and tests run only against the local test database."""

from __future__ import annotations

from tests.integration.safety import TEST_DB


def test_server_is_postgres_16(pool):
    with pool.connection() as conn:
        version = conn.execute("SHOW server_version_num").fetchone()[0]
    assert 160000 <= int(version) < 170000


def test_connected_to_local_test_database(pool):
    with pool.connection() as conn:
        assert conn.execute("SELECT current_database()").fetchone()[0] == TEST_DB


def test_gen_random_uuid_available(pool):
    # Built in since PG 13; the schema will use it for primary keys.
    with pool.connection() as conn:
        value = conn.execute("SELECT gen_random_uuid()").fetchone()[0]
    assert len(str(value)) == 36


def test_concurrent_connections_and_rollback(pool):
    """Two pooled connections are distinct sessions, and a rolled-back write leaves no trace."""
    with pool.connection() as a, pool.connection() as b:
        pid_a = a.execute("SELECT pg_backend_pid()").fetchone()[0]
        pid_b = b.execute("SELECT pg_backend_pid()").fetchone()[0]
    assert pid_a != pid_b
    with pool.connection() as conn:
        try:
            with conn.transaction():
                conn.execute("CREATE TABLE phase0_rollback_probe (n int)")
                raise RuntimeError("force rollback")
        except RuntimeError:
            pass
        exists = conn.execute("SELECT to_regclass('phase0_rollback_probe')").fetchone()[0]
    assert exists is None
