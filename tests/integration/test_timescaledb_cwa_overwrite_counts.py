"""Opt-in CWA ingestion overwrite counts against an isolated local TimescaleDB."""

import pytest
from sqlalchemy.engine import Engine

from tests.scenarios.cwa_overwrite_counts import OVERWRITE_SCENARIOS


@pytest.mark.parametrize("scenario", OVERWRITE_SCENARIOS)
def test_cwa_ingestion_records_overwritten_prediction_inputs_on_timescaledb(
    scenario: str, data_explorer_timescaledb_engine: Engine
) -> None:
    """The counts equal the SQLite ones in test_pipeline_assets.py for every scenario."""
    run, expected = OVERWRITE_SCENARIOS[scenario]

    metadata = run(data_explorer_timescaledb_engine)

    assert {key: metadata[key] for key in expected} == expected
