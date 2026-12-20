"""Exact JSON to and from Postgres jsonb: Decimals stay Decimals, digits and scale intact.

psycopg's defaults use the standard json module: writing a Decimal raises TypeError, and
reading turns every number into a float (50.50 -> 50.5, long numbers lose digits). Our
payloads are parsed with parse_float=Decimal (app/transform/jsonio.py), so both defaults
are wrong for us. app/db/__init__.py registers these two functions with psycopg once, for
every connection. jsonb itself stores numbers as Postgres numeric, so it keeps them exactly.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from app.transform.jsonio import loads as exact_loads


def exact_dumps(value: Any, *, sort_keys: bool = False) -> str:
    """JSON text for `value`, writing each Decimal as the number it is (never a float).

    `sort_keys=True` gives a canonical form (same data, same text), used for hashing.
    """
    return _encode(value, sort_keys)


def _encode(value: Any, sort_keys: bool = False) -> str:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{value} cannot be stored as JSON")
        return str(value)  # e.g. "10.50", "-0", "1E+2": all valid JSON numbers
    if isinstance(value, dict):
        items = []
        pairs = sorted(value.items()) if sort_keys else value.items()
        for key, item in pairs:
            if not isinstance(key, str):
                raise TypeError(f"JSON object keys must be strings, not {type(key).__name__}")
            items.append(f"{json.dumps(key)}: {_encode(item, sort_keys)}")
        return "{" + ", ".join(items) + "}"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_encode(item, sort_keys) for item in value) + "]"
    # str, int, bool, None and float: the standard encoder is exact for these.
    return json.dumps(value, allow_nan=False)


__all__ = ["exact_dumps", "exact_loads"]
