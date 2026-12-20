"""Parse Tive JSON so numbers keep their exact decimal text (ADR-014).

`json.loads` would turn 2.675 into the binary float 2.67499999..., which then rounds
the wrong way. Parsing with `parse_float=Decimal` keeps "2.675" exactly. The worker
must parse stored payloads with this function too.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any


class PayloadDecodeError(ValueError):
    """The body is not JSON we are willing to interpret."""


def _reject_constant(name: str) -> Any:
    # Python's json module accepts NaN / Infinity / -Infinity, which are not JSON.
    raise PayloadDecodeError(f"non-finite number {name} is not valid JSON")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            # Python would silently keep the last value; which one did Tive mean?
            raise PayloadDecodeError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def loads(text: str | bytes) -> Any:
    """Parse JSON with exact decimals; reject NaN/Infinity and duplicate keys."""
    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except PayloadDecodeError:
        raise
    except (ValueError, UnicodeDecodeError) as exc:  # JSONDecodeError is a ValueError
        raise PayloadDecodeError(str(exc)) from None
