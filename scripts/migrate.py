"""Apply database migrations to DATABASE_URL. Safe to run again: applied files are skipped.

Usage: make migrate   (or: uv run python scripts/migrate.py)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg

from app.config import ConfigError, load_settings
from app.db.migrations import MigrationError, apply_migrations


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            applied = apply_migrations(conn)
    except (MigrationError, psycopg.Error) as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1
    if applied:
        print("Applied: " + ", ".join(applied))
    else:
        print("Database is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
