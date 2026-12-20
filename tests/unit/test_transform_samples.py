"""L1: every supplied sample transforms to exactly the values in docs/TEST_MATRIX.md.

Expected values are typed out by hand from the payloads and the documented rules, never
computed with the transformer's own helpers. Decimals are compared with their scale
(see `canon`), so 0.99 instead of 0.990 is a failure.
"""

from __future__ import annotations

import json

import pytest

from app.transform import transform
from tests.unit.transform_helpers import FIXTURES, D, canon, codes, sample, schema_errors

SENSOR_SCHEMA = "px-sensor-schema.json"
LOCATION_SCHEMA = "px-location-schema.json"


def head(device_id: str, imei: str, ts: int) -> dict:
    return {
        "device_id": device_id,
        "device_imei": imei,
        "timestamp": ts,
        "provider": "Tive",
        "type": "Active",
    }


def sensor(h, temperature, humidity=None, light=None, accel=None) -> dict:
    accelerometer = None
    if accel is not None:
        x, y, z, magnitude = accel
        accelerometer = {"x": D(x), "y": D(y), "z": D(z), "magnitude": D(magnitude)}
    return {
        **h,
        "temperature": None if temperature is None else D(temperature),
        "humidity": None if humidity is None else D(humidity),
        "light_level": None if light is None else D(light),
        "accelerometer": accelerometer,
        "tilt": None,
        "box_open": None,
    }


def address(street, locality, state, postal, country, full) -> dict:
    return {
        "street": street,
        "locality": locality,
        "state": state,
        "country": country,
        "postal_code": postal,
        "full_address": full,
    }


def location(
    h,
    lat,
    lon,
    accuracy=None,
    category=None,
    source=None,
    addr=None,
    battery=None,
    dbm=None,
    wifi=None,
) -> dict:
    return {
        **h,
        "latitude": D(lat),
        "longitude": D(lon),
        "altitude": None,
        "location_accuracy": accuracy,
        "location_accuracy_category": category,
        "location_source": source,
        "address": addr,
        "battery_level": battery,
        "cellular_dbm": None if dbm is None else D(dbm),
        "cellular_network_type": None,
        "cellular_operator": None,
        "wifi_access_points": wifi,
    }


A = head("A571992", "863257063350583", 1739215646000)
A_LATER = head("A571992", "863257063350583", 1739216546000)
B3 = head("B234567", "866088073468440", 1739302046000)
B4 = head("B234567", "866088073468440", 1739305646000)
E = head("E567890", "866088073468443", 1739561246000)  # seconds x 1000
C = head("C345678", "866088073468441", 1739388446000)
F = head("F678901", "866088073468444", 1739734046000)
D11 = head("D456789", "866088073468442", 1739474846000)
B12 = head("B234567", "866088073468440", 1739647646000)
HUNTS_POINT = "114 Hunts Point Market, Bronx, NY 10474, USA"
CL = "CL-13686/PHARMA-SHIP/COLD-LOGISTICS"
INV = "INV-45678/VACCINE-BATCH"

# number: (sensor record, probe, location record, (shipment_id, public_id),
#          sensor errors, location errors, warnings)
EXPECTED = {
    1: (
        sensor(A, "10.08", "38.7", "0.0", ("-0.563", "-0.438", "0.688", "0.990")),
        "9.94",
        location(
            A,
            "40.810562",
            "-73.879285",
            23,
            "High",
            "WiFi",
            address("114 Hunts Point Market", "Bronx", "NY", "10474", "USA", HUNTS_POINT),
            65,
            "-100.00",
            5,
        ),
        (CL, "40X614N4WC"),
        [],
        [],
        [],
    ),
    2: (
        sensor(A, "10.00"),
        "10.13",
        None,
        None,
        [],
        [("out_of_range", "Location.Latitude")],
        [],
    ),
    3: (
        sensor(B3, "4.50", "55.3", "125.5", ("0.125", "-0.250", "0.980", "1.012")),
        "3.88",
        location(
            B3,
            "37.7749",
            "-122.4194",
            5,
            "High",
            "GPS",
            address(None, "San Francisco", "CA", "94102", "USA", "San Francisco, CA 94102, USA"),
            82,
            "-75.00",
            0,
        ),
        (INV, "7YK832MNP1"),
        [],
        [],
        [],
    ),
    4: (
        sensor(B4, "4.63", "55.0", "0.0", ("0.125", "-0.250", "0.976", "1.010")),
        None,  # 327.67 is a fault code
        location(
            B4,
            "37.5407",
            "-77.4360",
            5,
            "High",
            "GPS",
            address(None, "Richmond", "VA", "23219", "USA", "Richmond, VA 23219, USA"),
            82,
            "-74.00",
            0,
        ),
        (INV, "7YK832MNP1"),
        [],
        [],
        [("probe_fault_code", "ProbeTemperature.Celsius")],
    ),
    6: (
        sensor(E, "5.25", "47.2", "0.0", ("0.031", "-0.062", "1.001", "1.003")),
        "5.00",
        location(
            E,
            "37.9716",
            "-87.5711",
            8,
            "High",
            "GPS",
            address(None, "Evansville", "IN", "47708", "USA", "Evansville, IN 47708, USA"),
            74,
            "-78.00",
            0,
        ),
        ("PO-88213/BIOLOGICS-LANE", "3MQ7R2TX8K"),
        [],
        [],
        [("epoch_seconds_converted", "EntryTimeEpoch")],
    ),
    7: (
        sensor(C, "-18.50", "25.0", "0.0", ("0.000", "0.000", "0.995", "0.995")),
        None,  # -32768 is a fault code
        location(
            C,
            "51.5074",
            "-0.1278",
            500,
            "Medium",
            "Cellular",
            address(None, "London", None, None, "UK", "London, UK"),
            45,
            "-90.00",
            0,
        ),
        (None, None),
        [],
        [],
        [("probe_fault_code", "ProbeTemperature.Celsius")],
    ),
    8: (
        sensor(A_LATER, "10.50", "39.1", "0.0", ("-0.500", "-0.438", "0.750", "0.991")),
        "10.25",
        location(
            A_LATER,
            "40.81091",
            "-73.87902",
            25,
            "High",
            "WiFi",
            address("114 Hunts Point Market", "Bronx", "NY", "10474", "USA", HUNTS_POINT),
            64,
            "-100.00",
            5,
        ),
        (CL, "40X614N4WC"),
        [],
        [],
        # Fahrenheit is also a string but isn't stored, so it isn't mentioned.
        [
            ("numeric_string_coerced", "Temperature.Celsius"),
            ("numeric_string_coerced", "Cellular.Dbm"),
        ],
    ),
    9: (
        sensor(A, "10.00"),
        "9.88",
        None,
        None,
        [],
        [("out_of_range", "Location.Longitude")],
        [],
    ),
    10: (
        sensor(F, "6.13", "41.0", "3.2", ("-0.063", "0.016", "0.996", "0.998")),
        "6.00",
        location(
            F,
            "43.0731",
            "-89.4012",
            31,
            "High",
            "WiFi",
            address(None, "Madison", "WI", "53703", "USA", "Madison, WI 53703, USA"),
            58,
            "-88.00",
            6,
        ),
        ("MW-20441/CLINICAL-SUPPLY", "9PL4WD6ZQ2"),
        [],
        [],
        [],
    ),
    11: (
        sensor(D11, "22.00"),
        None,  # both probe values null: no warning
        location(D11, "35.6762", "139.6503"),
        (None, None),
        [],
        [],
        [],
    ),
    12: (
        sensor(B12, "4.75", "54.8", "0.0", ("0.094", "-0.188", "0.984", "1.008")),
        "4.63",
        location(
            B12,
            "35.2271",
            "-80.8431",
            6,
            "High",
            "GPS",
            address(None, "Charlotte", "NC", "28202", "USA", "Charlotte, NC 28202, USA"),
            76,
            "-72.00",
            0,
        ),
        (INV, "7YK832MNP1"),
        [],
        [],
        [("utc_mismatch", "EntryTimeUtc")],
    ),
}

PAYLOAD_ACCOUNT = {
    1: 478,
    2: None,
    3: 478,
    4: 478,
    6: 478,
    7: 478,
    8: 478,
    9: None,
    10: 999,
    11: None,
    12: 478,
}


def test_every_sample_has_an_expectation():
    assert sorted([*EXPECTED, 5, 13]) == list(range(1, 14))


@pytest.mark.parametrize("number", sorted(EXPECTED))
def test_sample_transforms_exactly(number):
    exp_sensor, exp_probe, exp_location, exp_shipment, s_err, l_err, warns = EXPECTED[number]
    result = transform(sample(number))

    assert result.identity_errors == ()
    h = exp_sensor["device_id"], exp_sensor["device_imei"], exp_sensor["timestamp"]
    ident = result.identity
    assert (ident.device_id, ident.device_imei, ident.timestamp_ms) == h
    assert ident.payload_account_id == PAYLOAD_ACCOUNT[number]

    assert codes(result.sensor_errors) == s_err
    assert canon(result.sensor.record.model_dump()) == canon(exp_sensor)
    assert canon(result.sensor.probe_temperature) == canon(exp_probe and D(exp_probe))

    assert codes(result.location_errors) == l_err
    if exp_location is None:
        assert result.location is None
    else:
        assert canon(result.location.record.model_dump()) == canon(exp_location)
        assert (result.location.shipment_id, result.location.public_shipment_id) == exp_shipment

    assert codes(result.warnings) == warns


@pytest.mark.parametrize("number", [5, 13])
def test_samples_without_device_id_are_rejected_before_either_part(number):
    result = transform(sample(number))
    assert result.identity is None
    assert codes(result.identity_errors) == [("missing", "DeviceId")]
    assert result.sensor is None and result.location is None
    assert result.sensor_errors == () and result.location_errors == ()
    # #13: EntityName "A571992" differs from DeviceName "Ship33CABOL"; that's normal
    # (EntityName is user-editable) and not reported.
    assert result.warnings == ()


@pytest.mark.parametrize("number", range(1, 14))
def test_every_produced_record_validates_against_the_px_schemas(number):
    result = transform(sample(number))
    if result.sensor:
        assert schema_errors(result.sensor.record.model_dump(), SENSOR_SCHEMA) == []
    if result.location:
        assert schema_errors(result.location.record.model_dump(), LOCATION_SCHEMA) == []


def _schema_example(name: str) -> dict:
    from app.transform import loads

    return loads((FIXTURES / name).read_text())["examples"][0]


def test_sample_1_sensor_equals_the_px_schema_example():
    assert canon(transform(sample(1)).sensor.record.model_dump()) == canon(
        _schema_example(SENSOR_SCHEMA)
    )


def test_sample_1_location_equals_the_px_schema_example_except_street():
    """ADR-017: we fill `street`; the px example leaves it null for the same address."""
    record = transform(sample(1)).location.record.model_dump()
    example = _schema_example(LOCATION_SCHEMA)
    assert example["address"]["street"] is None
    assert record["address"]["street"] == "114 Hunts Point Market"
    record = json.loads(json.dumps(record, default=str))  # plain copy to edit
    record["address"]["street"] = None
    assert record == json.loads(json.dumps(example, default=str))


def test_warning_messages_carry_the_raw_value():
    probe = transform(sample(4)).warnings[0]
    assert probe.raw == D("327.67") and "327.67" in probe.message
    utc = transform(sample(12)).warnings[0]
    assert utc.raw == "2025-02-15T14:27:26Z"
    assert "-5 h" in utc.message and "-18000000 ms" in utc.message
    seconds = transform(sample(6)).warnings[0]
    assert seconds.raw == 1739561246 and "1739561246000" in seconds.message
