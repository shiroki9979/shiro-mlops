"""Migration 0014 scenario: the whole-response columns accept NULL, shared across dialects."""

from datetime import timedelta
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.schema_migrations import MIGRATIONS, apply_schema_migrations
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.taipower_supply_demand_repository import TaipowerSupplyDemandRepository
from shiro_mlops.data.taipower_unit_generation_repository import TaipowerUnitGenerationRepository
from tests.helpers import forecast_release, supply_demand_snapshot, township_forecast
from tests.scenarios.fetch_time import FIRST, SLOT, observation, observation_batch, unit_batch

WHOLE_RESPONSE_TABLES = (
    "raw_cwa_observation_batch",
    "raw_cwa_forecast_release",
    "raw_taipower_supply_demand_snapshot",
    "raw_taipower_unit_generation_batch",
)
_BEFORE = tuple(
    migration for migration in MIGRATIONS if migration.id < "0014_allow_null_whole_responses"
)


def _rows(engine: Engine, table: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(text(f"SELECT * FROM {table}")).mappings()]


def rows_survive_the_migration_and_accept_null_payloads(engine: Engine) -> None:
    """``engine`` holds the baseline DDL only; each table gets one row before the migration."""
    apply_schema_migrations(engine, migrations=_BEFORE)
    weather = CWAWeatherStore(engine)
    weather.upsert_cwa_observation_batch(observation_batch(FIRST, observation(20.0, 60.0)))
    weather.upsert_cwa_forecast_releases(
        [forecast_release(SLOT, (township_forecast(SLOT + timedelta(hours=1), 20.0),))]
    )
    TaipowerSupplyDemandRepository(engine, auto_init=False).upsert(
        supply_demand_snapshot(SLOT), fetched_at=FIRST
    )
    TaipowerUnitGenerationRepository(engine, auto_init=False).upsert(
        unit_batch(FIRST, {"A": 10.0}), fetched_at=FIRST
    )
    before = {table: _rows(engine, table) for table in WHOLE_RESPONSE_TABLES}
    keys = {
        table: inspect(engine).get_pk_constraint(table)["constrained_columns"]
        for table in WHOLE_RESPONSE_TABLES
    }

    ensure_timescale_hypertables(engine)

    inspector = inspect(engine)
    for table in WHOLE_RESPONSE_TABLES:
        assert len(before[table]) == 1, table
        assert _rows(engine, table) == before[table]
        assert inspector.get_pk_constraint(table)["constrained_columns"] == keys[table]
        with engine.begin() as connection:
            connection.execute(text(f"UPDATE {table} SET raw_payload = NULL"))
        assert _rows(engine, table)[0]["raw_payload"] is None
