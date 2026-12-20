"""Create an API key for an account and print it once. Only its SHA-256 is stored.

Usage: make key ACCOUNT=478 NAME=reviewer
   or: uv run python scripts/create_api_key.py --account 478 --name reviewer

The account is created if it does not exist yet (named --account-name, or "Account N").
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import psycopg

from app.config import ConfigError, load_settings
from app.db import repo


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--account", type=int, required=True, help="Tive AccountId, e.g. 478")
    parser.add_argument("--name", required=True, help="what the key is for, e.g. reviewer")
    parser.add_argument("--account-name", help="name for a new account")
    args = parser.parse_args(argv)
    if args.account < 0:
        parser.error("--account must be zero or more")
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        with psycopg.connect(settings.database_url) as conn:  # commits on success
            repo.ensure_account(conn, args.account, args.account_name or f"Account {args.account}")
            key, record = repo.create_api_key(conn, args.account, args.name)
    except psycopg.Error as exc:
        print(f"Could not create the key: {exc}", file=sys.stderr)
        return 1
    print(f"Created key {record.key_prefix}… ({record.name}) for account {record.account_id}.")
    print("Store it now; it cannot be shown again:")
    print(key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
