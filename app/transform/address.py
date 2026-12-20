"""Best-effort split of Tive's FormattedAddress into PAXAFE address parts (ADR-017).

Assumes the US-style comma format "street, locality, ST 12345, Country". Anything that
doesn't fit keeps only `full_address`; we never guess.

    "114 Hunts Point Market, Bronx, NY 10474, USA" -> street, locality, state, postal, country
    "Boston, MA 02101, USA"                        -> locality, state, postal, country
    "London, UK"                                   -> locality, country
    "Paris, Ile-de-France, France"                 -> full_address only
"""

from __future__ import annotations

import re

from app.transform.models import Address

_STATE_POSTAL = re.compile(r"(?P<state>[A-Z]{2}) (?P<postal>[0-9]{5}(?:-[0-9]{4})?)")


def parse_address(formatted: str) -> Address:
    address: dict[str, str | None] = {
        "street": None,
        "locality": None,
        "state": None,
        "country": None,
        "postal_code": None,
        "full_address": formatted,
    }
    parts = [part.strip() for part in formatted.split(",")]
    if len(parts) < 2 or any(not part for part in parts):
        return Address(**address)  # no commas, or an empty segment: not a format we understand
    *rest, country = parts
    state_postal = _STATE_POSTAL.fullmatch(rest[-1])
    if state_postal:
        rest = rest[:-1]
        address["state"] = state_postal["state"]
        address["postal_code"] = state_postal["postal"]
        if rest:
            address["locality"] = rest[-1]
        if len(rest) > 1:
            address["street"] = ", ".join(rest[:-1])
    elif len(rest) == 1:
        address["locality"] = rest[0]  # "London, UK"
    else:
        return Address(**address)  # several parts but no US state/postal: don't guess
    address["country"] = country
    return Address(**address)
