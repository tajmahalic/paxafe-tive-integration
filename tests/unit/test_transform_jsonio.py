"""JSON parsing keeps exact decimals and refuses ambiguous input."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.transform import PayloadDecodeError, loads


def test_floats_become_exact_decimals():
    data = loads('{"a": 2.675, "b": 38.70000076293945, "c": 10, "d": -0.0}')
    assert data["a"] == Decimal("2.675") and str(data["a"]) == "2.675"
    assert str(data["b"]) == "38.70000076293945"
    assert data["c"] == 10 and type(data["c"]) is int
    assert isinstance(data["d"], Decimal)


def test_bytes_accepted():
    assert loads(b'{"x": 1.5}') == {"x": Decimal("1.5")}


@pytest.mark.parametrize("text", ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'])
def test_non_finite_numbers_rejected(text):
    with pytest.raises(PayloadDecodeError, match="non-finite"):
        loads(text)


def test_duplicate_keys_rejected():
    with pytest.raises(PayloadDecodeError, match="duplicate key 'Temperature'"):
        loads('{"Temperature": {"Celsius": 1}, "Temperature": {"Celsius": 99}}')


def test_nested_duplicate_keys_rejected():
    with pytest.raises(PayloadDecodeError):
        loads('{"Location": {"Latitude": 1, "Latitude": 2}}')


@pytest.mark.parametrize("text", ["", "{", "not json", b"\xff\xfe\x00"])
def test_malformed_json_raises_one_error_type(text):
    with pytest.raises(PayloadDecodeError):
        loads(text)


def test_enormous_integer_is_a_decode_error():
    with pytest.raises(PayloadDecodeError):
        loads('{"EntryTimeEpoch": ' + "9" * 5000 + "}")  # Python's int-string limit
