"""ADR-014: half away from zero, exact from the decimal text, fixed scale."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.transform.rounding import NumberTooLarge, round_half_up, round_to_int

D = Decimal


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        ("0.0005", 3, "0.001"),
        ("-0.0005", 3, "-0.001"),  # away from zero, not towards +inf
        ("0.00049999", 3, "0.000"),
        ("-0.5625", 3, "-0.563"),  # the px schema example
        ("-0.4375", 3, "-0.438"),
        ("0.6875", 3, "0.688"),
        ("2.675", 2, "2.68"),  # 2.67499999... as a binary float
        ("1.005", 2, "1.01"),  # 1.00499999... as a binary float
        ("10.125", 2, "10.13"),
        ("9.875", 2, "9.88"),
        ("-18.5", 2, "-18.50"),
        ("38.70000076293945", 1, "38.7"),
        ("0.9901862198596787", 3, "0.990"),  # keeps the trailing zero
        ("0", 1, "0.0"),
        ("125.5", 1, "125.5"),
        ("-100", 2, "-100.00"),
        ("1E+2", 1, "100.0"),
        ("0.05", 1, "0.1"),
        ("-0.05", 1, "-0.1"),
        ("0.04", 1, "0.0"),
    ],
)
def test_round_half_up(value, places, expected):
    result = round_half_up(D(value), places)
    assert str(result) == expected


@pytest.mark.parametrize(("value", "places"), [("-0.0004", 3), ("-0.0", 1), ("-0.004", 2)])
def test_negative_zero_becomes_zero(value, places):
    result = round_half_up(D(value), places)
    assert result.is_zero() and not result.is_signed()


@pytest.mark.parametrize(
    ("value", "expected"), [("50.4", 50), ("50.5", 51), ("-50.5", -51), ("0.5", 1), ("23", 23)]
)
def test_round_to_int(value, expected):
    assert round_to_int(D(value)) == expected


def test_python_round_would_get_the_schema_example_wrong():
    """Why we don't use round(): banker's rounding on floats gives -0.562."""
    assert round(-0.5625, 3) == -0.562
    assert str(round_half_up(D("-0.5625"), 3)) == "-0.563"


def test_huge_value_is_rejected_not_silently_wrong():
    with pytest.raises(NumberTooLarge):
        round_half_up(D("1E+400"), 2)


@pytest.mark.parametrize("value", [1.5, 2, True, "1.5"])
def test_only_decimals_are_accepted(value):
    with pytest.raises(TypeError):
        round_half_up(value, 1)


def test_every_accepted_reading_can_be_rounded_at_every_px_precision():
    """The input model refuses numbers beyond rules.MAX_ABS_READING and knows nothing about
    PAXAFE's precision. This keeps that safe: rounding any accepted value can't fail."""
    from app.transform import rules

    places = [
        rules.TEMPERATURE_PLACES,
        rules.PROBE_PLACES,
        rules.HUMIDITY_PLACES,
        rules.LIGHT_PLACES,
        rules.ACCELEROMETER_PLACES,
        rules.CELLULAR_DBM_PLACES,
        0,  # accuracy, rounded to whole metres
    ]
    biggest = rules.MAX_ABS_READING - Decimal("0.0000001")  # many digits, just under the limit
    for value in (rules.MAX_ABS_READING, -rules.MAX_ABS_READING, biggest, -biggest):
        for p in places:
            round_half_up(value, p)  # must not raise
