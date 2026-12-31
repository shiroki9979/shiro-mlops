"""Opt-in raw-response import acceptance against a local TimescaleDB (ADR-0021 §2.4).

Imports and rebuilds empty tables, so every test runs in a schema of its own.
"""

import pytest
from sqlalchemy.engine import Engine

from tests.scenarios.raw_import import SCENARIOS


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_import_on_timescaledb(scenario: str, import_timescaledb_engine: Engine) -> None:
    SCENARIOS[scenario](import_timescaledb_engine)
