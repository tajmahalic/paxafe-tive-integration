"""The supplied exercise files are present, unmodified, and usable as test data."""

from __future__ import annotations

import hashlib
import json

import pytest
from jsonschema import Draft7Validator

SCHEMAS = ["tive-incoming-schema.json", "px-sensor-schema.json", "px-location-schema.json"]


def _load(fixtures_dir, name):
    return json.loads((fixtures_dir / name).read_text())


def test_fixtures_match_recorded_checksums(fixtures_dir):
    lines = (fixtures_dir / "SHA256SUMS").read_text().strip().splitlines()
    recorded = {name: digest for digest, name in (line.split() for line in lines)}
    on_disk = {p.name for p in fixtures_dir.glob("*.json")}
    assert set(recorded) == on_disk == {*SCHEMAS, "sample-tive-payloads.json"}
    for name, digest in recorded.items():
        actual = hashlib.sha256((fixtures_dir / name).read_bytes()).hexdigest()
        assert actual == digest, f"{name} differs from the supplied original"


def test_thirteen_sample_payloads(fixtures_dir):
    samples = _load(fixtures_dir, "sample-tive-payloads.json")["payloads"]
    assert len(samples) == 13
    for sample in samples:
        assert {"name", "description", "payload"} <= sample.keys()
        assert isinstance(sample["payload"], dict)


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_is_valid_draft7(fixtures_dir, name):
    Draft7Validator.check_schema(_load(fixtures_dir, name))


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_examples_validate(fixtures_dir, name):
    schema = _load(fixtures_dir, name)
    examples = schema.get("examples", [])
    assert examples, f"{name} has no examples to check"
    validator = Draft7Validator(schema)
    for example in examples:
        errors = [e.message for e in validator.iter_errors(example)]
        assert not errors, f"{name} example invalid: {errors}"


def test_incoming_schema_flags_known_bad_samples(fixtures_dir):
    """Sanity check of the test data itself: the samples with no DeviceId (#5, #13)
    and the out-of-range coordinates (#2, #9) are the ones the incoming schema rejects
    on those grounds. Expected *transform* behaviour is specified in TEST_MATRIX.md."""
    validator = Draft7Validator(_load(fixtures_dir, "tive-incoming-schema.json"))
    samples = _load(fixtures_dir, "sample-tive-payloads.json")["payloads"]
    missing_device_id = {
        i
        for i, s in enumerate(samples, 1)
        if any(
            "'DeviceId' is a required property" in e.message
            for e in validator.iter_errors(s["payload"])
        )
    }
    assert missing_device_id == {5, 13}
    bad_coordinates = {
        i
        for i, s in enumerate(samples, 1)
        if any(e.path and e.path[0] == "Location" for e in validator.iter_errors(s["payload"]))
    }
    assert {2, 9} <= bad_coordinates
