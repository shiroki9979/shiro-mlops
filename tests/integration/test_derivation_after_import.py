"""The hourly load derivation after an import, on SQLite.

tests/integration/test_timescaledb_run_start_import.py runs the same on TimescaleDB.
"""

import pytest
from dagster import DagsterInstance
from sqlalchemy.engine import Engine

from tests.scenarios.derivation_after_import import SCENARIOS, run_scenario


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_derivation_after_import(
    scenario: str, sqlite_engine: Engine, dagster_instance: DagsterInstance
) -> None:
    run_scenario(scenario, sqlite_engine, dagster_instance)
