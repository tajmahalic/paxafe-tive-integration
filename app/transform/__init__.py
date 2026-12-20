"""Pure, deterministic Tive -> PAXAFE transformation.

Must not import FastAPI, psycopg or boto3, or know about earlier messages
(enforced by tests/unit/test_transform_purity.py).

Usage: `transform(loads(raw_body))`. Parse with `loads` so decimals stay exact.
"""

from app.transform.jsonio import PayloadDecodeError, loads
from app.transform.result import Identity, Issue, LocationPart, SensorPart, TransformResult
from app.transform.tive import transform

__all__ = [
    "Identity",
    "Issue",
    "LocationPart",
    "PayloadDecodeError",
    "SensorPart",
    "TransformResult",
    "loads",
    "transform",
]
