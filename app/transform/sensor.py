"""TivePayload -> PAXAFE SensorRecord (px-sensor-schema.json).

| PAXAFE field    | Tive source               | Rule (applied when read, see payload.py)    |
|-----------------|---------------------------|---------------------------------------------|
| temperature     | Temperature.Celsius       | core field; 2 dp; null allowed              |
| humidity        | Humidity.Percentage       | 1 dp; 0-100 else null + warning             |
| light_level     | Light.Lux                 | 1 dp; >= 0 else null + warning              |
| accelerometer   | Accelerometer.X/Y/Z/G     | 3 dp each; G -> magnitude; null if absent   |
| tilt, box_open  | (not provided by Tive)    | null                                        |
| (ours) probe    | ProbeTemperature.Celsius  | 2 dp; fault codes -> null + warning         |

Fahrenheit values are ignored: PAXAFE stores Celsius only.
"""

from __future__ import annotations

from decimal import Decimal

from app.transform import rules
from app.transform.models import Accelerometer, SensorRecord
from app.transform.payload import TivePayload
from app.transform.result import Identity


def build_sensor(tive: TivePayload, identity: Identity) -> SensorRecord:
    """Only called when the Temperature section was valid."""
    if tive.Temperature is None:
        raise ValueError("build_sensor needs a valid Temperature section")
    accel = tive.Accelerometer
    return SensorRecord(
        device_id=identity.device_id,
        device_imei=identity.device_imei,
        timestamp=identity.timestamp_ms,
        provider=rules.PROVIDER,
        type=rules.DEVICE_TYPE,
        temperature=tive.Temperature.Celsius,
        humidity=tive.Humidity.Percentage if tive.Humidity else None,
        light_level=tive.Light.Lux if tive.Light else None,
        accelerometer=(
            Accelerometer(x=accel.X, y=accel.Y, z=accel.Z, magnitude=accel.G)
            if accel is not None
            else None
        ),
        tilt=None,
        box_open=None,
    )


def probe_temperature(tive: TivePayload) -> Decimal | None:
    """Our own column, stored beside the sensor record (not in the px schema)."""
    return tive.ProbeTemperature.Celsius if tive.ProbeTemperature else None
