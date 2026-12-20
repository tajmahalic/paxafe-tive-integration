"""Decimal rounding, half away from zero (ADR-014).

The px schema example rounds -0.5625 to -0.563, which is half away from zero
(ROUND_HALF_UP in Python's decimal module). Python's round() rounds half to even on
binary floats and gives -0.562.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext


class NumberTooLarge(ValueError):
    """The value has too many digits to round to the requested places."""


def round_half_up(value: Decimal, places: int) -> Decimal:
    """Round to `places` decimal places; the result always has exactly that many.

    Negative zero is normalized to zero, so -0.0004 rounds to 0.000 (not -0.000).
    """
    if not isinstance(value, Decimal) or isinstance(value, bool):
        raise TypeError(f"expected Decimal, got {type(value).__name__}")
    with localcontext() as ctx:
        ctx.prec = 40  # plenty for any real reading; larger values are rejected below
        try:
            rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            raise NumberTooLarge(f"{value} is too large to round") from None
    return rounded.copy_abs() if rounded.is_zero() else rounded


def round_to_int(value: Decimal) -> int:
    """Round half away from zero to a whole number."""
    return int(round_half_up(value, 0))


def can_round(value: Decimal, places: int) -> bool:
    """Whether round_half_up(value, places) would succeed. The input model checks this so
    that rounding later, when the PAXAFE record is built, cannot fail."""
    try:
        round_half_up(value, places)
    except NumberTooLarge:
        return False
    return True


def round_or_none(value: Decimal | None, places: int) -> Decimal | None:
    return None if value is None else round_half_up(value, places)
