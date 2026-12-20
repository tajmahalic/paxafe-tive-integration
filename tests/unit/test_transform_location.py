"""Location part: coordinates (core), optional fields, accuracy, source, extras."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.transform import transform
from tests.unit.transform_helpers import DELETE, canon, codes, schema_errors, with_fields

D = Decimal
LOC = "px-location-schema.json"


def run(**changes):
    return transform(with_fields(**changes))


@pytest.mark.parametrize(
    ("lat", "lon"),
    [(90, 180), (-90, -180), (D("90.0"), D("-180.000000")), (0, 0), (D("-0.0"), D("0.0"))],
)
def test_coordinate_boundaries_are_valid(lat, lon):
    result = run(Location__Latitude=lat, Location__Longitude=lon)
    assert result.location_errors == ()
    assert result.location.model_dump()["latitude"] == D(lat)
    if D(lat).is_zero():
        assert not result.location.model_dump()["latitude"].is_signed()  # -0.0 normalized
    assert schema_errors(result.location.model_dump(), LOC) == []


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"Location__Latitude": D("90.000001")}, ("out_of_range", "Location.Latitude")),
        ({"Location__Latitude": D("-90.000001")}, ("out_of_range", "Location.Latitude")),
        ({"Location__Longitude": D("180.000001")}, ("out_of_range", "Location.Longitude")),
        ({"Location__Longitude": -181}, ("out_of_range", "Location.Longitude")),
        ({"Location__Latitude": None}, ("missing", "Location.Latitude")),
        ({"Location__Latitude": DELETE}, ("missing", "Location.Latitude")),
        ({"Location__Latitude": "north"}, ("invalid_number", "Location.Latitude")),
        ({"Location__Latitude": True}, ("invalid_type", "Location.Latitude")),
        ({"Location__Latitude": float("nan")}, ("not_finite", "Location.Latitude")),
        ({"Location__Longitude": D("Infinity")}, ("not_finite", "Location.Longitude")),
        ({"Location": None}, ("missing", "Location")),
        ({"Location": DELETE}, ("missing", "Location")),
        ({"Location": "Bronx"}, ("invalid_type", "Location")),
        ({"Location": [D("40.8"), D("-73.8")]}, ("invalid_type", "Location")),
    ],
)
def test_bad_coordinates_invalidate_only_the_location(changes, error):
    result = run(**changes)
    assert result.location is None
    assert codes(result.location_errors) == [error]
    assert result.sensor is not None and result.sensor_errors == ()


def test_both_coordinates_bad_reports_both():
    result = run(Location__Latitude=D("95"), Location__Longitude=D("-200"))
    assert codes(result.location_errors) == [
        ("out_of_range", "Location.Latitude"),
        ("out_of_range", "Location.Longitude"),
    ]


def test_clean_numeric_string_latitude_is_coerced():
    result = run(Location__Latitude="40.5")
    assert result.location.model_dump()["latitude"] == D("40.5")
    assert codes(result.warnings) == [("numeric_string_coerced", "Location.Latitude")]


def test_coordinates_keep_their_exact_value():
    """No decimal places are specified for coordinates, so nothing is rounded."""
    result = run(Location__Latitude=D("40.81056234"), Location__Longitude=D("-77.4360"))
    assert str(result.location.model_dump()["latitude"]) == "40.81056234"
    assert str(result.location.model_dump()["longitude"]) == "-77.4360"


@pytest.mark.parametrize(
    ("metres", "accuracy", "category"),
    [
        (0, 0, "High"),
        (50, 50, "High"),
        (D("50.4"), 50, "High"),
        (D("50.5"), 51, "Medium"),  # rounded half-up first, then categorised
        (500, 500, "Medium"),
        (D("500.4"), 500, "Medium"),
        (501, 501, "Low"),
        (100000, 100000, "Low"),
        (None, None, None),
    ],
)
def test_accuracy_and_category(metres, accuracy, category):
    record = run(Location__Accuracy__Meters=metres).location.model_dump()
    assert record["location_accuracy"] == accuracy
    assert type(record["location_accuracy"]) in (int, type(None))
    assert record["location_accuracy_category"] == category


@pytest.mark.parametrize(
    ("changes", "warning"),
    [
        ({"Location__Accuracy__Meters": -5}, "out_of_range"),
        ({"Location__Accuracy__Meters": "far"}, "invalid_number"),
        ({"Location__Accuracy": "23m"}, "invalid_type"),
        ({"Location__Accuracy": None}, None),
        ({"Location__Accuracy": DELETE}, None),
    ],
)
def test_bad_or_missing_accuracy_is_null(changes, warning):
    result = run(**changes)
    record = result.location.model_dump()
    assert record["location_accuracy"] is None and record["location_accuracy_category"] is None
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])


def test_accuracy_uses_meters_only():
    """Kilometers/Miles are ignored even when Meters is missing (no guessing)."""
    record = run(Location__Accuracy={"Kilometers": D("0.023")}).location.model_dump()
    assert record["location_accuracy"] is None


@pytest.mark.parametrize(
    ("method", "source", "warning"),
    [
        ("gps", "GPS", None),
        ("wifi", "WiFi", None),
        ("cell", "Cellular", None),
        (None, None, None),
        (DELETE, None, None),
        ("bluetooth", None, "unknown_value"),
        ("GPS", None, "unknown_value"),  # the Tive enum is lowercase
        (1, None, "invalid_type"),
    ],
)
def test_location_source_mapping(method, source, warning):
    result = run(Location__LocationMethod=method)
    assert result.location.model_dump()["location_source"] == source
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])


@pytest.mark.parametrize(
    ("changes", "expected", "warning"),
    [
        ({"Battery__Percentage": 0}, 0, None),  # zero battery is not "no battery"
        ({"Battery__Percentage": 100}, 100, None),
        ({"Battery__Percentage": 101}, None, "out_of_range"),
        ({"Battery__Percentage": -1}, None, "out_of_range"),
        ({"Battery__Percentage": "full"}, None, "invalid_type"),
        ({"Battery__Percentage": "65"}, 65, "numeric_string_coerced"),
        ({"Battery__Percentage": D("64.5")}, None, "invalid_type"),
        ({"Battery__Percentage": D("65.0")}, None, "invalid_type"),
        ({"Battery__Percentage": True}, None, "invalid_type"),
        ({"Battery": None}, None, None),
        ({"Battery": 65}, None, "invalid_type"),
    ],
)
def test_battery_level(changes, expected, warning):
    result = run(**changes)
    assert result.location.model_dump()["battery_level"] == expected
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])
    assert schema_errors(result.location.model_dump(), LOC) == []


@pytest.mark.parametrize(
    ("raw", "expected", "warning"),
    [
        (-100, "-100.00", None),
        (D("-150"), "-150.00", None),
        (D("-50"), "-50.00", None),
        (D("-151"), None, "out_of_range"),
        (D("-49.99"), None, "out_of_range"),
        (D("-87.125"), "-87.13", None),
        ("-100", "-100.00", "numeric_string_coerced"),
        ("strong", None, "invalid_number"),
        (None, None, None),
    ],
)
def test_cellular_dbm(raw, expected, warning):
    result = run(Cellular__Dbm=raw)
    assert canon(result.location.model_dump()["cellular_dbm"]) == canon(expected and D(expected))
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])


@pytest.mark.parametrize(
    ("raw", "expected", "warning"),
    [
        (0, 0, None),
        (5, 5, None),
        (-1, None, "out_of_range"),
        (D("2.5"), None, "invalid_type"),
        (None, None, None),
        (10**15, 10**15, None),  # the reading limit
        (10**15 + 1, None, "out_of_range"),  # beyond it: would not fit a bigint column safely
    ],
)
def test_wifi_access_points(raw, expected, warning):
    result = run(Location__WifiAccessPointUsedCount=raw)
    assert result.location.model_dump()["wifi_access_points"] == expected
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])


@pytest.mark.parametrize(
    ("raw", "expected_address", "warning"),
    [
        (None, None, None),
        (DELETE, None, None),
        ("", None, None),
        ("   ", None, None),
        (42, None, "invalid_type"),
    ],
)
def test_missing_or_bad_address_is_null(raw, expected_address, warning):
    result = run(Location__FormattedAddress=raw)
    assert result.location.model_dump()["address"] == expected_address
    assert [c for c, _ in codes(result.warnings)] == ([warning] if warning else [])


def test_unparseable_address_keeps_full_address():
    address = run(Location__FormattedAddress="Shibuya City, Tokyo 150-0002, Japan")
    assert address.location.model_dump()["address"] == {
        "street": None,
        "locality": None,
        "state": None,
        "country": None,
        "postal_code": None,
        "full_address": "Shibuya City, Tokyo 150-0002, Japan",
    }


def test_shipment_extras_and_not_in_px_record():
    result = run(ShipmentId=None, PublicShipmentId=123)
    assert result.shipment_id is None
    assert result.public_shipment_id is None
    assert codes(result.warnings) == [("invalid_type", "PublicShipmentId")]
    assert "shipment_id" not in result.location.model_dump()


def test_optional_problems_are_warnings_even_when_location_is_invalid():
    result = run(Location__Latitude=D("95"), Battery__Percentage=101)
    assert result.location is None
    assert codes(result.warnings) == [("out_of_range", "Battery.Percentage")]


def test_fixed_null_fields():
    record = run().location.model_dump()
    assert record["altitude"] is None
    assert record["cellular_network_type"] is None
    assert record["cellular_operator"] is None


def test_shipment_ids_are_none_when_the_location_record_is_invalid():
    """Shipment IDs belong with the location record: no record, no IDs."""
    result = run(Location__Latitude=D("95"))
    assert result.location is None
    assert result.shipment_id is None and result.public_shipment_id is None
    assert run().shipment_id is not None  # sample #1 does have one


def test_an_absurdly_long_integer_string_is_an_optional_field_problem_not_a_rejection():
    """Python refuses int() on strings over 4,300 digits. That must stay a warning on the
    optional field, not escape and reject the whole message."""
    result = run(Battery__Percentage="1" * 5000)
    assert result.identity_errors == ()
    assert result.location is not None and result.location.battery_level is None
    assert codes(result.warnings) == [("out_of_range", "Battery.Percentage")]
