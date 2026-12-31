"""Opt-in fetch time scenarios of the ingestion tables against an isolated local TimescaleDB."""

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from tests.scenarios.fetch_time import SCENARIOS


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ingestion_tables_follow_fetch_times_on_timescaledb(
    scenario: str, isolated_schema_engine: Engine
) -> None:
    """The scenarios assert the literals they assert on SQLite in tests/unit/test_fetch_time.py."""
    ensure_timescale_hypertables(isolated_schema_engine)

    SCENARIOS[scenario](isolated_schema_engine)
