"""ADR-017: best-effort US-style address parsing; full_address always kept."""

from __future__ import annotations

import pytest

from app.transform.address import parse_address


def parts(street, locality, state, postal, country):
    return {
        "street": street,
        "locality": locality,
        "state": state,
        "postal_code": postal,
        "country": country,
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "114 Hunts Point Market, Bronx, NY 10474, USA",
            parts("114 Hunts Point Market", "Bronx", "NY", "10474", "USA"),
        ),
        ("Boston, MA 02101, USA", parts(None, "Boston", "MA", "02101", "USA")),
        ("London, UK", parts(None, "London", None, None, "UK")),
        (
            "Suite 5, 1 Main St, Springfield, IL 62701-1234, USA",
            parts("Suite 5, 1 Main St", "Springfield", "IL", "62701-1234", "USA"),
        ),
        ("NY 10474, USA", parts(None, None, "NY", "10474", "USA")),
        ("  Bronx ,  NY 10474 , USA ", parts(None, "Bronx", "NY", "10474", "USA")),
        # Not a format we understand: everything but full_address is null.
        ("Paris, Ile-de-France, France", parts(None, None, None, None, None)),
        ("Tokyo", parts(None, None, None, None, None)),
        ("Bronx,, USA", parts(None, None, None, None, None)),
        ("Bronx, ny 10474, USA", parts(None, None, None, None, None)),  # lowercase state
        ("Bronx, NY 1047, USA", parts(None, None, None, None, None)),  # 4-digit ZIP
    ],
)
def test_parse_address(text, expected):
    result = parse_address(text).model_dump()
    assert result["full_address"] == text
    assert {k: v for k, v in result.items() if k != "full_address"} == expected
