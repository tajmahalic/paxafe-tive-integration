"""The transformer is pure (ADR-011): no infrastructure imports, no mutation of its
input, the same output every time, and no crash on any JSON-shaped input."""

from __future__ import annotations

import ast
import copy
import random
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.transform import transform
from tests.unit.transform_helpers import canon, sample, schema_errors

TRANSFORM_DIR = Path(__file__).parents[2] / "app" / "transform"
FORBIDDEN = (
    "fastapi",
    "starlette",
    "psycopg",
    "psycopg_pool",
    "boto3",
    "botocore",
    "app.api",
    "app.db",
    "app.worker",
    "app.messaging",
    "app.config",
    "os",
    "time",
    "random",
    "uuid",
    "logging",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("path", sorted(TRANSFORM_DIR.glob("*.py")), ids=lambda p: p.name)
def test_no_infrastructure_or_side_effect_imports(path):
    bad = {n for n in _imports(path) for f in FORBIDDEN if n == f or n.startswith(f + ".")}
    assert not bad, f"{path.name} imports {sorted(bad)}"


def test_importing_the_transformer_loads_no_infrastructure_packages():
    """Catches indirect imports the AST check can't see."""
    code = (
        "import sys, app.transform; "
        "bad = [m for m in ('fastapi', 'psycopg', 'boto3', 'botocore') "
        "if m in sys.modules]; "
        "print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603 - fixed command, our own interpreter
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        cwd=TRANSFORM_DIR.parents[1],
    )
    assert out.stdout.strip() == ""


ODD_PAYLOADS = [
    {"Temperature": "x", "Location": [1], "Battery": {"Percentage": "full"}},
    {
        "DeviceId": "863257063350583",
        "DeviceName": "A",
        "EntryTimeEpoch": 1,
        "Temperature": {"Celsius": "10.5"},
        "Location": {
            "Latitude": "1",
            "Longitude": "2",
            "Accuracy": {"Meters": Decimal("50.5")},
            "FormattedAddress": "Bronx, NY 10474, USA",
        },
        "Accelerometer": {"X": Decimal("0.0005")},
        "ProbeTemperature": {"Celsius": -32768},
    },
]


@pytest.mark.parametrize("payload", [sample(n) for n in range(1, 14)] + ODD_PAYLOADS)
def test_input_is_never_mutated(payload):
    before = copy.deepcopy(payload)
    transform(payload)
    assert payload == before
    assert canon(payload) == canon(before)  # including Decimal scale


def test_output_records_are_frozen_and_do_not_alias_the_input():
    payload = sample(1)
    result = transform(payload)
    with pytest.raises(ValidationError):
        result.location.record.address.locality = "changed"
    with pytest.raises(ValidationError):
        result.sensor.record.temperature = None
    dumped = result.location.record.model_dump()
    dumped["address"]["locality"] = "changed"  # a dump is a fresh copy
    assert result.location.record.address.locality == "Bronx"
    assert payload == sample(1)
    probe = transform(sample(4)).warnings[0]
    assert probe.raw is not sample(4)["ProbeTemperature"]


@pytest.mark.parametrize("number", range(1, 14))
def test_repeated_transformations_are_identical(number):
    first = transform(sample(number))
    for _ in range(3):
        again = transform(sample(number))
        assert again == first
        assert canon(again.sensor.record.model_dump() if again.sensor else None) == canon(
            first.sensor.record.model_dump() if first.sensor else None
        )


# --- robustness: seeded random mutations of real samples --------------------------------

JUNK = [
    None,
    True,
    False,
    0,
    -1,
    "",
    "abc",
    "12.5",
    [],
    {},
    [1, 2],
    {"x": 1},
    Decimal("1E+400"),
    Decimal("-0.0"),
    Decimal("NaN"),
    float("inf"),
    10**30,
    Decimal("90.0000001"),
    "863257063350583",
]


def _paths(obj, prefix=()):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield (*prefix, key)
            yield from _paths(value, (*prefix, key))


def _mutations(seed: int, count: int):
    rng = random.Random(seed)  # noqa: S311 - test data, not security; same cases every run
    for _ in range(count):
        payload = sample(rng.randint(1, 13))
        for _ in range(rng.randint(1, 4)):
            paths = list(_paths(payload))
            if not paths:
                break
            *parents, leaf = rng.choice(paths)
            target = payload
            for key in parents:
                target = target[key]
            if rng.random() < 0.2:
                del target[leaf]
            else:
                target[leaf] = copy.deepcopy(rng.choice(JUNK))
        yield payload


def test_random_mutations_never_crash_and_valid_parts_always_match_the_schemas():
    checked = 0
    for payload in _mutations(seed=20261220, count=1500):
        result = transform(payload)  # must not raise
        if result.identity is None:
            assert result.identity_errors and result.sensor is None and result.location is None
            continue
        assert (result.sensor is None) == bool(result.sensor_errors)
        assert (result.location is None) == bool(result.location_errors)
        if result.sensor:
            assert schema_errors(result.sensor.record.model_dump(), "px-sensor-schema.json") == []
            checked += 1
        if result.location:
            assert (
                schema_errors(result.location.record.model_dump(), "px-location-schema.json") == []
            )
            checked += 1
    assert checked > 500  # the mutations exercised real outputs, not just rejections
