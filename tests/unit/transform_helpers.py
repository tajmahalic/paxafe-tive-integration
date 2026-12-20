"""Shared helpers for transformer tests. Nothing here calls the code under test's
internals: expected values in the tests are written out by hand."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft7Validator

from app.transform import loads

FIXTURES = Path(__file__).parents[1] / "fixtures" / "supplied"
D = Decimal


@cache
def _samples() -> list[dict[str, Any]]:
    return loads((FIXTURES / "sample-tive-payloads.json").read_text())["payloads"]


def sample(number: int) -> dict[str, Any]:
    """A fresh deep copy of supplied sample #number (1-based), decimals exact."""
    return copy.deepcopy(_samples()[number - 1]["payload"])


def sample_name(number: int) -> str:
    return _samples()[number - 1]["name"]


@cache
def _validator(name: str) -> Draft7Validator:
    schema = json.loads((FIXTURES / name).read_text())
    return Draft7Validator(schema)


def schema_errors(record: dict[str, Any], schema: str) -> list[str]:
    """Validate the record as produced (Decimals) and as it would travel as JSON."""
    as_json = json.loads(json.dumps(record, default=float))
    validator = _validator(schema)
    return [e.message for r in (record, as_json) for e in validator.iter_errors(r)]


def canon(value: Any) -> Any:
    """Make Decimal comparison exact, including scale: D('0.990') != D('0.99')."""
    if isinstance(value, Decimal):
        return ("Decimal", str(value))
    if isinstance(value, dict):
        return {k: canon(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [canon(v) for v in value]
    return value


def codes(issues) -> list[tuple[str, str]]:
    return [(issue.code, issue.field) for issue in issues]


_DELETE = object()
DELETE = _DELETE  # use as a value in `with_fields` to remove the key


def with_fields(number: int = 1, **changes: Any) -> dict[str, Any]:
    """Sample #number with fields replaced. Keys are dotted paths with "__" for ".":
    with_fields(Location__Latitude=D("95")). Use DELETE to remove a key."""
    payload = sample(number)
    for dotted, value in changes.items():
        *parents, leaf = dotted.split("__")
        target = payload
        for key in parents:
            target = target[key]
        if value is _DELETE:
            target.pop(leaf, None)
        else:
            target[leaf] = value
    return payload
