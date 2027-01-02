"""Backfill on SQLite; tests/integration/test_timescaledb_raw_backfill.py runs the same."""

import pytest
from sqlalchemy.engine import Engine

from tests.scenarios.raw_backfill import SCENARIOS


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_backfill(scenario: str, sqlite_engine: Engine) -> None:
    SCENARIOS[scenario](sqlite_engine)
