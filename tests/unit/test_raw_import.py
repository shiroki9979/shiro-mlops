"""Raw-response import on SQLite; tests/integration/test_timescaledb_raw_import.py runs the same."""

import pytest
from sqlalchemy.engine import Engine

from tests.scenarios.raw_import import SCENARIOS


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_import(scenario: str, sqlite_engine: Engine) -> None:
    SCENARIOS[scenario](sqlite_engine)
