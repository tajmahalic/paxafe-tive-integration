"""Pure, deterministic Tive -> PAXAFE transformation.

Must not import FastAPI, psycopg or boto3, or know about earlier messages
(enforced by tests/unit/test_transform_purity.py).

Usage: `transform(loads(raw_body))`. Parse with `loads` so decimals stay exact.
"""

from app.transform.jsonio import PayloadDecodeError, loads
from app.transform.models import Accelerometer, Address, LocationRecord, SensorRecord
from app.transform.payload import ReadContext, TivePayload
from app.transform.result import Identity, Issue, LocationPart, SensorPart, TransformResult
from app.transform.tive import transform

__all__ = [
    "Accelerometer",
    "Address",
    "Identity",
    "Issue",
    "LocationPart",
    "LocationRecord",
    "PayloadDecodeError",
    "ReadContext",
    "SensorPart",
    "SensorRecord",
    "TivePayload",
    "TransformResult",
    "loads",
    "transform",
]
