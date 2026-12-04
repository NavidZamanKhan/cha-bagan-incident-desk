"""Skip database integration only when no PostgreSQL configuration was supplied."""

import os
from pathlib import Path

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if "CHA_BAGAN_PG_PASSWORD_FILE" in os.environ:
        return
    for item in items:
        if item.path.is_relative_to(Path(__file__).parent):
            item.add_marker(pytest.mark.skip(reason="PostgreSQL configuration absent"))
