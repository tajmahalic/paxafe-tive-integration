"""The migration runner: applies files once, in order, atomically, and refuses drift."""

from __future__ import annotations

import shutil

import psycopg
import pytest

from app.db.migrations import MIGRATIONS_DIR, MigrationError, apply_migrations

EXPECTED_TABLES = {
    "accounts",
    "api_keys",
    "ingest_events",
    "sensor_readings",
    "location_readings",
    "reading_conflicts",
    "schema_migrations",
}


@pytest.fixture()
def empty_db(test_database_url):
    """A connection to the test database with an empty schema; re-migrated afterwards."""
    with psycopg.connect(test_database_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        yield conn
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        apply_migrations(conn)


def tables(conn) -> set[str]:
    rows = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
    return {r[0] for r in rows}


def test_applies_on_an_empty_database_and_a_rerun_does_nothing(empty_db):
    assert apply_migrations(empty_db) == ["001_init.sql", "002_worker.sql"]
    assert tables(empty_db) == EXPECTED_TABLES
    assert apply_migrations(empty_db) == []
    assert empty_db.execute("SELECT version FROM schema_migrations").fetchall() == [
        ("001",),
        ("002",),
    ]


def test_a_failing_migration_leaves_nothing_behind(empty_db, tmp_path):
    shutil.copy(MIGRATIONS_DIR / "001_init.sql", tmp_path)
    (tmp_path / "002_broken.sql").write_text("CREATE TABLE half_done (n int); SELECT 1 / 0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        apply_migrations(empty_db, tmp_path)
    assert "half_done" not in tables(empty_db)
    versions = empty_db.execute("SELECT version FROM schema_migrations").fetchall()
    assert versions == [("001",)]  # 001 committed on its own; 002 rolled back


def test_an_edited_applied_migration_is_refused(db, tmp_path):
    shutil.copy(MIGRATIONS_DIR / "002_worker.sql", tmp_path)
    (tmp_path / "001_init.sql").write_text((MIGRATIONS_DIR / "001_init.sql").read_text() + "\n-- x")
    with pytest.raises(MigrationError, match="edited after it was applied"):
        apply_migrations(db, tmp_path)


def test_an_applied_migration_missing_from_disk_is_refused(db, tmp_path):
    with pytest.raises(MigrationError, match="missing from disk"):
        apply_migrations(db, tmp_path)


def setup_001_and_003(conn, directory):
    """Apply 001 and a small 003 to an empty database, from `directory`."""
    shutil.copy(MIGRATIONS_DIR / "001_init.sql", directory)
    (directory / "003_extra.sql").write_text("CREATE TABLE extra_three (n int);")
    assert apply_migrations(conn, directory) == ["001_init.sql", "003_extra.sql"]


def test_all_applied_files_are_checked_before_anything_is_applied(empty_db, tmp_path):
    """An edit to an applied file later in the list must stop a pending earlier one."""
    setup_001_and_003(empty_db, tmp_path)
    (tmp_path / "003_extra.sql").write_text("CREATE TABLE extra_three (n bigint);")  # edited
    (tmp_path / "002_new.sql").write_text("CREATE TABLE new_two (n int);")
    with pytest.raises(MigrationError, match=r"003_extra\.sql was edited"):
        apply_migrations(empty_db, tmp_path)
    assert "new_two" not in tables(empty_db)


def test_a_new_file_older_than_an_applied_one_is_refused(empty_db, tmp_path):
    setup_001_and_003(empty_db, tmp_path)
    (tmp_path / "002_new.sql").write_text("CREATE TABLE new_two (n int);")
    with pytest.raises(MigrationError, match="older than applied migration 003"):
        apply_migrations(empty_db, tmp_path)
    assert "new_two" not in tables(empty_db)


def test_badly_named_files_are_refused(db, tmp_path):
    shutil.copy(MIGRATIONS_DIR / "001_init.sql", tmp_path)
    (tmp_path / "2_oops.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match=r"NNN_description\.sql"):
        apply_migrations(db, tmp_path)


def test_needs_an_autocommit_connection(migrated_url):
    with psycopg.connect(migrated_url) as conn, pytest.raises(MigrationError, match="autocommit"):
        apply_migrations(conn)
