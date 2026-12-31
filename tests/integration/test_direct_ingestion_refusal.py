"""The direct ingestion assets refuse to run in a stack that imports raw responses from S3."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from dagster import AssetsDefinition, DagsterEventType, materialize

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.assets import (
    CWA_SOURCE,
    TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE,
    TAIPOWER_SUPPLY_DEMAND_SOURCE,
    TAIPOWER_UNIT_GENERATION_SOURCE,
    raw_cwa_station_observation,
    raw_cwa_township_forecast,
    raw_taipower_load,
    raw_taipower_regional_supply_demand_snapshot,
    raw_taipower_supply_demand_snapshot,
    raw_taipower_unit_generation_snapshot,
)
from shiro_mlops.pipelines.schedules import taipower_supply_demand_snapshot_schedule
from tests.helpers import (
    FIXTURES_DIR,
    REEXECUTION,
    FixtureCWASource,
    FixtureSource,
    canonical_observation_batch,
    forecast_release,
    scheduled_run_tags,
    township_forecast,
)
from tests.scenarios.fetch_time import INGESTION_TABLES, stored_rows

TICK = datetime(2026, 9, 5, 17, 30, tzinfo=ZoneInfo("Asia/Taipei"))
HOUR = datetime(2026, 9, 5, 17, 0)
OBSERVED = pd.DataFrame(
    {"datetime": [HOUR], "location": ["Taipei"], "temperature": [28.0], "relative_humidity": [70.0]}
)
SCHEDULED = scheduled_run_tags(taipower_supply_demand_snapshot_schedule, TICK)
RUN_TAGS = {
    "scheduled": SCHEDULED,
    "manual": {},
    "reexecution": SCHEDULED | REEXECUTION,
}


def _text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _forecast_source() -> FixtureCWASource:
    three_day = forecast_release(HOUR, (township_forecast(HOUR, 28.0),))
    weekly = replace(three_day, dataset_id="F-D0047-091")
    return FixtureCWASource(forecast_releases={"F-D0047-089": three_day, "F-D0047-091": weekly})


@dataclass(frozen=True)
class DirectIngestion:
    """One direct ingestion asset and a source stand-in whose response it could store."""

    asset: AssetsDefinition
    source_key: str
    source: Callable[[], Any]


INGESTIONS = [
    DirectIngestion(
        raw_taipower_supply_demand_snapshot,
        TAIPOWER_SUPPLY_DEMAND_SOURCE,
        lambda: FixtureSource(json.loads(_text("taipower_supply_demand_sample.json"))),
    ),
    DirectIngestion(
        raw_taipower_regional_supply_demand_snapshot,
        TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE,
        lambda: FixtureSource(_text("taipower_regional_supply_demand_sample.csv")),
    ),
    DirectIngestion(
        raw_taipower_unit_generation_snapshot,
        TAIPOWER_UNIT_GENERATION_SOURCE,
        lambda: FixtureSource(json.loads(_text("taipower_unit_generation_sample.json"))),
    ),
    DirectIngestion(
        raw_cwa_station_observation,
        CWA_SOURCE,
        lambda: FixtureCWASource(canonical_observation_batch(OBSERVED)),
    ),
    DirectIngestion(raw_cwa_township_forecast, CWA_SOURCE, _forecast_source),
]


@pytest.fixture
def s3_import_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")


@pytest.mark.usefixtures("s3_import_mode")
@pytest.mark.parametrize("tags", RUN_TAGS.values(), ids=RUN_TAGS.keys())
@pytest.mark.parametrize("ingestion", INGESTIONS, ids=lambda ingestion: ingestion.asset.op.name)
def test_an_ingestion_asset_fails_before_fetching_or_writing(
    ingestion: DirectIngestion,
    tags: dict[str, str],
    test_repo: TimeSeriesRepository,
    dagster_instance,
) -> None:
    source = ingestion.source()

    result = materialize(
        [ingestion.asset],
        resources={"time_series_repo": test_repo, ingestion.source_key: source},
        tags=tags,
        instance=dagster_instance,
        raise_on_error=False,
    )

    assert not result.success
    assert not source.calls
    assert {table: stored_rows(test_repo.engine, table) for table in INGESTION_TABLES} == {
        table: [] for table in INGESTION_TABLES
    }
    [failure] = result.get_step_failure_events()
    description = failure.step_failure_data.user_failure_data.description
    assert "RAW_RESPONSES_S3_BUCKET is set" in description
    assert "only the import writes ingested data" in description
    assert "unset RAW_RESPONSES_S3_BUCKET" in description
    retries = [e for e in result.all_events if e.event_type is DagsterEventType.STEP_UP_FOR_RETRY]
    assert retries == [], "waiting cannot change the mode, so the retry policy must not apply"


@pytest.mark.usefixtures("s3_import_mode")
def test_the_hourly_load_derivation_still_runs(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    result = materialize(
        [raw_taipower_load], resources={"time_series_repo": test_repo}, instance=dagster_instance
    )

    assert result.success
