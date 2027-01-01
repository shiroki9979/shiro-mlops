"""Fetch time (抓取時刻, ADR-0021): what an ingestion table holds depends only on which responses
were fetched when, never on the order they were written in."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.repository import TimeSeriesRepository
from tests.helpers import (
    forecast_release,
    regional_supply_demand_snapshots,
    supply_demand_snapshot,
    unit_generation_batch,
)
from tests.scenarios.fetch_time import (
    INGESTION_TABLES,
    SCENARIOS,
    SLOT,
    observation,
    observation_batch,
    stored_rows,
)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ingestion_tables_follow_fetch_times_on_sqlite(
    scenario: str, sqlite_engine: Engine
) -> None:
    SCENARIOS[scenario](sqlite_engine)


@pytest.mark.parametrize(
    "write",
    [
        lambda repo: repo.cwa_weather_store.upsert_cwa_observation_batch(
            replace(observation_batch(SLOT, observation(20.0, 60.0)), fetched_at=None)
        ),
        lambda repo: repo.cwa_weather_store.upsert_cwa_forecast_releases(
            [replace(forecast_release(SLOT, ()), fetched_at=None)]
        ),
        lambda repo: repo.supply_demand_store.upsert(supply_demand_snapshot(), fetched_at=None),
        lambda repo: repo.regional_supply_demand_store.upsert(
            regional_supply_demand_snapshots(), fetched_at=None
        ),
        lambda repo: repo.unit_generation_store.upsert(unit_generation_batch(), fetched_at=None),
    ],
    ids=["observation", "forecast", "supply-demand", "regional", "unit"],
)
def test_a_response_without_a_fetch_time_is_refused(
    test_repo: TimeSeriesRepository, write: Callable[[TimeSeriesRepository], Any]
) -> None:
    """No store falls back to the present: the write fails and stores nothing."""
    with pytest.raises(ValueError, match="instant is required"):
        write(test_repo)

    assert all(stored_rows(test_repo.engine, table) == [] for table in INGESTION_TABLES)
