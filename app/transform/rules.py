"""Every mapping constant and assumption in one place (see docs/DECISIONS.md).

Changing a rule here changes behaviour everywhere; the tests pin the current values.
"""

from __future__ import annotations

from decimal import Decimal

# Fixed output values (ADR-025).
PROVIDER = "Tive"
DEVICE_TYPE = "Active"  # px schema: "Active for real-time trackers"

# Identity (Tive schema: DeviceId is a 15-digit IMEI; EntryTimeEpoch is epoch ms).
IMEI_PATTERN = r"[0-9]{15}"  # [0-9], not \d: \d also matches non-ASCII digits
# ADR-012 (assumption): integers below this are epoch *seconds* (sample #6).
# 100_000_000_000 ms is 1973-03-03; 100_000_000_000 s is the year 5138.
EPOCH_SECONDS_BELOW = 100_000_000_000
# px schema: int64. ADR-029 (assumption): no real reading is after year 9999, and Postgres
# timestamps can't hold the full int64 range, so the limit is 9999-12-31T23:59:59.999Z.
MAX_TIMESTAMP_MS = 253_402_300_799_999
UTC_TOLERANCE_MS = 1000  # EntryTimeUtc has whole seconds

# Decimal places per output field (px schema descriptions, ADR-014: half away from zero).
TEMPERATURE_PLACES = 2
PROBE_PLACES = 2  # our own column; same precision as temperature
HUMIDITY_PLACES = 1
LIGHT_PLACES = 1
ACCELEROMETER_PLACES = 3
CELLULAR_DBM_PLACES = 2

# Input ranges from the Tive schema (minimum/maximum). Optional fields outside them
# become null with a warning (ADR-026); latitude/longitude invalidate the location part.
LATITUDE_RANGE = (Decimal(-90), Decimal(90))
LONGITUDE_RANGE = (Decimal(-180), Decimal(180))
HUMIDITY_RANGE = (Decimal(0), Decimal(100))
LIGHT_MIN = Decimal(0)
DBM_RANGE = (Decimal(-150), Decimal(-50))
BATTERY_RANGE = (0, 100)

# ADR-027 (assumption): no real reading is this large. Any number beyond it is refused
# as out_of_range when read. It keeps absurd values (1E+400) out, and it is far below
# the point where rounding to any px precision could fail (a test checks that).
MAX_ABS_READING = Decimal(10) ** 15

# ADR-015 (assumption): probe values that mean "no reading" (0x7FFF / 100, int16 min).
PROBE_FAULT_CODES = frozenset({Decimal("327.67"), Decimal("-32768")})

# ADR-016 (assumption): accuracy category thresholds in whole metres (inclusive).
ACCURACY_HIGH_MAX_M = 50
ACCURACY_MEDIUM_MAX_M = 500

# ADR-025: Tive LocationMethod -> PAXAFE location_source (the px example uses "WiFi").
LOCATION_SOURCES = {"gps": "GPS", "wifi": "WiFi", "cell": "Cellular"}
