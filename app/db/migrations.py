"""Apply the numbered SQL files in migrations/ in order, each exactly once.

Each file runs in its own transaction together with its row in `schema_migrations`, so a
failed migration leaves nothing behind. An advisory lock stops two runners (for example
two deploys starting at once) from applying the same file twice. The checksum of every
applied file is stored: if an applied file is later edited, `apply_migrations` refuses to
run instead of silently leaving the database different from the files. All of
these checks run before any pending migration is applied.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_FILE_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
_LOCK_ID = 7_141_995_301  # any fixed number; identifies this runner's advisory lock


class MigrationError(RuntimeError):
    """The migrations on disk and the database disagree."""


@dataclass(frozen=True)
class Migration:
    version: str  # "001"
    name: str  # "001_init.sql"
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Every migration file, in version order. Other files (README.md) are ignored."""
    found = []
    for path in sorted(directory.glob("*.sql")):
        match = _FILE_NAME.match(path.name)
        if not match:
            raise MigrationError(f"{path.name}: migration files are named NNN_description.sql")
        found.append(Migration(match.group(1), path.name, path.read_text(encoding="utf-8")))
    versions = [m.version for m in found]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"two migration files share a version: {versions}")
    return found


def apply_migrations(conn: psycopg.Connection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every migration not yet applied. Returns the names applied (empty if none).

    `conn` must be in autocommit mode: each migration gets its own transaction here.
    """
    if not conn.autocommit:
        raise MigrationError("apply_migrations needs an autocommit connection")
    migrations = load_migrations(directory)
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                 version     text PRIMARY KEY,
                 name        text NOT NULL,
                 checksum    text NOT NULL,
                 applied_at  timestamptz NOT NULL DEFAULT now())"""
        )
        applied = dict(conn.execute("SELECT version, checksum FROM schema_migrations").fetchall())
        _check_against_applied(migrations, applied)
        done = []
        for migration in migrations:
            if migration.version in applied:
                continue
            with conn.transaction():
                conn.execute(migration.sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                    (migration.version, migration.name, migration.checksum),
                )
            done.append(migration.name)
        return done
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))


def _check_against_applied(migrations: list[Migration], applied: dict[str, str]) -> None:
    """Refuse to apply anything unless every applied migration is unchanged on disk, and
    every pending one is newer than all applied ones. Checked before the first is run."""
    on_disk = {m.version: m for m in migrations}
    missing = sorted(set(applied) - set(on_disk))
    if missing:
        raise MigrationError(f"applied migrations missing from disk: {missing}")
    for version, checksum in applied.items():
        if on_disk[version].checksum != checksum:
            raise MigrationError(
                f"{on_disk[version].name} was edited after it was applied; "
                "add a new migration instead"
            )
    newest = max(applied, default="")
    late = [m.name for m in migrations if m.version not in applied and m.version < newest]
    if late:
        raise MigrationError(f"{late} are older than applied migration {newest}; renumber them")
