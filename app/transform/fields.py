"""Read single Tive fields into clean Python values, or explain why not.

Readers raise `FieldProblem`. The caller decides what a problem means: an error for a
core field (the part is invalid) or a warning for an optional one (the field becomes
null, ADR-026). Readers never modify the payload.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from app.transform.result import Issue
from app.transform.rounding import NumberTooLarge, round_half_up

_CLEAN_DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?")  # ADR-013: "10.5", "-100"
_CLEAN_INTEGER = re.compile(r"-?[0-9]+")


class FieldProblem(Exception):
    def __init__(self, code: str, message: str, raw: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.raw = raw

    def issue(self, field: str, suffix: str = "") -> Issue:
        return Issue(self.code, field, self.message + suffix, copy.deepcopy(self.raw))


def _type_name(raw: Any) -> str:
    return "null" if raw is None else type(raw).__name__


def child(obj: dict[str, Any] | None, key: str) -> Any:
    """obj[key]; None when obj is None or the key is absent. Missing and null are the
    same for optional fields; required fields check `key in obj` themselves."""
    if obj is None:
        return None
    return obj.get(key)


def read_object(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise FieldProblem("invalid_type", f"expected an object, got {_type_name(raw)}", raw)
    return raw


def read_decimal(raw: Any, field: str, warnings: list[Issue]) -> Decimal:
    """A finite number. A clean numeric string is converted with a warning (ADR-013)."""
    if isinstance(raw, bool):  # bool is a subclass of int in Python
        raise FieldProblem("invalid_type", "expected a number, got a boolean", raw)
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, Decimal | float):
        value = raw if isinstance(raw, Decimal) else Decimal(repr(raw))
        if not value.is_finite():
            raise FieldProblem("not_finite", f"expected a finite number, got {raw}", raw)
        return value
    if isinstance(raw, str):
        if not _CLEAN_DECIMAL.fullmatch(raw):
            raise FieldProblem("invalid_number", f"{raw!r} is not a number", raw)
        warnings.append(
            Issue("numeric_string_coerced", field, f"numeric string {raw!r} read as a number", raw)
        )
        return Decimal(raw)
    raise FieldProblem("invalid_type", f"expected a number, got {_type_name(raw)}", raw)


def round_value(value: Decimal, places: int, raw: Any) -> Decimal:
    try:
        return round_half_up(value, places)
    except NumberTooLarge:
        raise FieldProblem("out_of_range", f"{value} is too large", raw) from None


def read_rounded(raw: Any, field: str, warnings: list[Issue], places: int) -> Decimal:
    return round_value(read_decimal(raw, field, warnings), places, raw)


def read_integer(raw: Any, field: str, warnings: list[Issue]) -> int:
    """A JSON integer. A clean integer string is converted with a warning (ADR-013).
    Fractions (65.5) and integral decimals (65.0) are refused: the Tive schema says integer."""
    if isinstance(raw, bool):
        raise FieldProblem("invalid_type", "expected an integer, got a boolean", raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _CLEAN_INTEGER.fullmatch(raw):
        warnings.append(
            Issue(
                "numeric_string_coerced", field, f"numeric string {raw!r} read as an integer", raw
            )
        )
        return int(raw)
    raise FieldProblem("invalid_type", f"expected an integer, got {_type_name(raw)} {raw!r}", raw)


def read_string(raw: Any) -> str:
    if not isinstance(raw, str):
        raise FieldProblem("invalid_type", f"expected a string, got {_type_name(raw)}", raw)
    return raw


def check_range[T](value: T, low: Any, high: Any, raw: Any) -> T:
    if (low is not None and value < low) or (high is not None and value > high):
        bounds = f"[{'' if low is None else low}, {'' if high is None else high}]"
        raise FieldProblem("out_of_range", f"{value} is outside {bounds}", raw)
    return value


def optional[T](field: str, raw: Any, read: Callable[[Any], T], warnings: list[Issue]) -> T | None:
    """Read an optional value: null/missing gives None silently; a problem gives None
    plus a warning saying the field was set to null (ADR-026)."""
    if raw is None:
        return None
    try:
        return read(raw)
    except FieldProblem as problem:
        warnings.append(problem.issue(field, "; set to null"))
        return None


def optional_object(field: str, raw: Any, warnings: list[Issue]) -> dict[str, Any] | None:
    """An optional nested object (Humidity, Battery, ...). A non-object is ignored with a
    warning, and every field inside it is then null."""
    return optional(field, raw, read_object, warnings)
