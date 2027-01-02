"""Migration 0015 scenario: what each issue records of the import, shared across dialects."""

import json
from dataclasses import replace
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.schema_migrations import MIGRATIONS, apply_schema_migrations
from shiro_mlops.core.storage_time import to_storage_time
from shiro_mlops.data.issued_forecast import (
    ImportAtIssue,
    IssuedForecast,
    IssuedForecastStep,
    SourceAtIssue,
)
from shiro_mlops.data.issued_forecast_repository import IssuedForecastRepository
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST

_BEFORE = tuple(
    migration for migration in MIGRATIONS if migration.id < "0015_add_issued_forecast_import_state"
)
EARLIER = datetime(2026, 12, 20, 8, 15)
FORECAST = IssuedForecast(
    issued_at=datetime(2026, 12, 20, 9, 15),
    load_anchor=datetime(2026, 12, 20, 8, 0),
    status=ForecastMode.DEGRADED,
    model_sha256="a" * 64,
    mlflow_model_version=None,
    steps=(IssuedForecastStep(datetime(2026, 12, 20, 9, 0), 30000.0),),
    import_state=ImportAtIssue(
        outcome="lock_not_acquired",
        sources=(
            SourceAtIssue("taipower_supply_demand", "never_imported", None),
            SourceAtIssue(
                "taipower_regional_supply_demand",
                "verified",
                datetime(2026, 12, 20, 9, 10, 4, 250000),
            ),
            SourceAtIssue("cwa_observation", "unreachable", datetime(2026, 12, 20, 8, 10, 7)),
        ),
    ),
)


def earlier_issues_have_no_import_state_and_new_ones_read_back_as_written(engine: Engine) -> None:
    """``engine`` holds the baseline DDL only; one forecast is issued before the migration."""
    apply_schema_migrations(engine, migrations=_BEFORE)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO issued_forecast (issued_at, load_anchor, status, model_sha256) "
                "VALUES (:issued_at, :load_anchor, 'normal', :model_sha256)"
            ),
            {
                "issued_at": to_storage_time(EARLIER),
                "load_anchor": to_storage_time(EARLIER - timedelta(minutes=15)),
                "model_sha256": "b" * 64,
            },
        )

    ensure_timescale_hypertables(engine)
    ensure_timescale_hypertables(engine)

    store = IssuedForecastRepository(engine, auto_init=False)
    earlier = store.fetch(DYNAMIC_HORIZON_FORECAST, EARLIER)
    assert earlier is not None and earlier.import_state is None
    assert store.insert(DYNAMIC_HORIZON_FORECAST, FORECAST) is True
    assert store.insert(DYNAMIC_HORIZON_FORECAST, replace(FORECAST, import_state=None)) is False
    assert (
        store.fetch(DYNAMIC_HORIZON_FORECAST, FORECAST.issued_at)
        == store.fetch_latest(DYNAMIC_HORIZON_FORECAST)
        == FORECAST
    )
    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT import_state FROM issued_forecast WHERE import_state IS NOT NULL")
        ).scalar_one()
    assert json.loads(stored) == {
        "outcome": "lock_not_acquired",
        "sources": {
            "taipower_supply_demand": {"state": "never_imported", "watermark": None},
            "taipower_regional_supply_demand": {
                "state": "verified",
                "watermark": "2026-12-20T09:10:04.250000+08:00",
            },
            "cwa_observation": {
                "state": "unreachable",
                "watermark": "2026-12-20T08:10:07+08:00",
            },
        },
    }
