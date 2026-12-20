"""API key format and hashing (ADR-019). No I/O: storage is in app/db/repo.py.

A key is `pxk_` followed by 32 random bytes, URL-safe base64 (43 characters). Only its
SHA-256 is stored. Keys are high-entropy, so a fast hash is enough; a password hash
(bcrypt, argon2) would only slow down every request.
"""

from __future__ import annotations

import hashlib
import secrets

KEY_PREFIX = "pxk_"
PREFIX_LENGTH = 12  # "pxk_" + 8 random characters: enough to tell keys apart in logs


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def key_prefix(key: str) -> str:
    """The part of a key that is safe to log and store in plain text."""
    return key[:PREFIX_LENGTH]
