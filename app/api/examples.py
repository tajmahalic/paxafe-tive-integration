"""Request examples for Swagger: three supplied Tive samples, copied verbatim.

tests/unit/test_api_contracts.py checks that each one still equals its supplied
sample (tests/fixtures/supplied/sample-tive-payloads.json), so they cannot drift.
The samples are copied here because `tests/` is not in the Docker image.
"""

from typing import Any

# name -> (supplied sample number, summary, payload)
TIVE_EXAMPLES: dict[str, tuple[int, str, dict[str, Any]]] = {
    "full": (
        1,
        "Standard Temperature Shipment",
        {
            "EntityName": "A571992",
            "EntryTimeEpoch": 1739215646000,
            "EntryTimeUtc": "2025-02-10T19:27:26Z",
            "Cellular": {"SignalStrength": "Poor", "Dbm": -100},
            "Temperature": {"Celsius": 10.078125, "Fahrenheit": 50.140625},
            "ProbeTemperature": {"Celsius": 9.9375, "Fahrenheit": 49.8875},
            "Humidity": {"Percentage": 38.70000076293945},
            "Accelerometer": {"G": 0.9901862198596787, "X": -0.5625, "Y": -0.4375, "Z": 0.6875},
            "Light": {"Lux": 0},
            "Battery": {"Percentage": 65, "Estimation": "N/A", "IsCharging": False},
            "Shipment": {
                "Id": "CL-13686/PHARMA-SHIP/COLD-LOGISTICS",
                "Description": None,
                "DeviceId": "866088073468439",
                "ShipFrom": {
                    "Latitude": 26.09891,
                    "Longitude": -98.18494,
                    "FormattedAddress": "1460 E Hi Line Rd, Pharr, TX 78577, USA",
                },
                "ShipTo": {
                    "Latitude": 40.815468,
                    "Longitude": -73.8805,
                    "FormattedAddress": "772 Edgewater Rd, Bronx, NY 10474, USA",
                },
                "Carrier": "EXCALIBUR",
            },
            "AccountId": 478,
            "DeviceId": "863257063350583",
            "DeviceName": "A571992",
            "ShipmentId": "CL-13686/PHARMA-SHIP/COLD-LOGISTICS",
            "PublicShipmentId": "40X614N4WC",
            "Location": {
                "Latitude": 40.810562,
                "Longitude": -73.879285,
                "FormattedAddress": "114 Hunts Point Market, Bronx, NY 10474, USA",
                "LocationMethod": "wifi",
                "Accuracy": {"Meters": 23, "Kilometers": 0.023, "Miles": 0.014291572942945556},
                "GeolocationSourceName": "skyhook",
                "CellTowerUsedCount": 1,
                "WifiAccessPointUsedCount": 5,
            },
        },
    ),
    "cellular_location_only": (
        7,
        "Cellular Location Only",
        {
            "EntityName": "C345678",
            "EntryTimeEpoch": 1739388446000,
            "EntryTimeUtc": "2025-02-12T19:27:26Z",
            "Cellular": {"SignalStrength": "Fair", "Dbm": -90},
            "Temperature": {"Celsius": -18.5, "Fahrenheit": -1.3},
            "ProbeTemperature": {"Celsius": -32768, "Fahrenheit": -58950.4},
            "Humidity": {"Percentage": 25.0},
            "Accelerometer": {"G": 0.995, "X": 0.0, "Y": 0.0, "Z": 0.995},
            "Light": {"Lux": 0},
            "Battery": {"Percentage": 45, "Estimation": "Days", "IsCharging": False},
            "Shipment": None,
            "AccountId": 478,
            "DeviceId": "866088073468441",
            "DeviceName": "C345678",
            "ShipmentId": None,
            "PublicShipmentId": None,
            "Location": {
                "Latitude": 51.5074,
                "Longitude": -0.1278,
                "FormattedAddress": "London, UK",
                "LocationMethod": "cell",
                "Accuracy": {"Meters": 500, "Kilometers": 0.5, "Miles": 0.31},
                "GeolocationSourceName": "cell-triangulation",
                "CellTowerUsedCount": 3,
                "WifiAccessPointUsedCount": 0,
            },
        },
    ),
    "minimal": (
        11,
        "Minimal Data Payload",
        {
            "EntryTimeEpoch": 1739474846000,
            "EntityName": "D456789",
            "DeviceId": "866088073468442",
            "DeviceName": "D456789",
            "Temperature": {"Celsius": 22.0, "Fahrenheit": 71.6},
            "ProbeTemperature": {"Celsius": None, "Fahrenheit": None},
            "Location": {
                "Latitude": 35.6762,
                "Longitude": 139.6503,
                "LocationMethod": None,
                "Accuracy": None,
            },
        },
    ),
}
