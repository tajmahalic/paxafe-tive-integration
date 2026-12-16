"""Shared pytest configuration.

Tests under tests/integration are marked `integration` automatically. They need
`make up`. If the services are missing they FAIL with a clear message rather than
skip, so a green run always means the integration checks actually ran.
"""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "supplied"
INTEGRATION_DIR = Path(__file__).parent / "integration"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if INTEGRATION_DIR in Path(item.fspath).parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES
