"""CWA ingestion overwrite counts, shared across database dialects.

Each scenario ingests two batches through the ingestion asset and returns the second
materialization's metadata. Keys sit far from real ingestion so the scenarios can run on a
shared acceptance database, and every scenario deletes what it wrote.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from dagster import AssetsDefinition, materialize
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.cwa_client import (
    CWAForecastRelease,
    CWAObservationBatch,
    CWAStationObservation,
    CWATownshipForecast,
)
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.assets import (
    CWA_SOURCE,
    raw_cwa_station_observation,
    raw_cwa_township_forecast,
)
from tests.helpers import FixtureCWASource

OVERWRITE_STATION_ID = "overwrite-466920"
OVERWRITE_OBSERVED_AT = datetime(2000, 1, 4, 10, 0)
OVERWRITE_ISSUED_AT = datetime(2000, 1, 5, 11, 0)
OVERWRITE_GEOCODE = "ow-63000050"
# 第一批的首次寫入時間改成遠早於第二批，覆寫若重設了 created_at 必然看得出來。
FIRST_WRITTEN_AT = datetime(2000, 1, 4, 10, 5)

Metadata = dict[str, Any]


def observation_null_filled(engine: Engine) -> Metadata:
    """The second batch fills a temperature the first batch left empty."""
    with _observation_cleanup(engine):
        _ingest_observation(engine, temperature_c=None, relative_humidity_pct=70.0)
        _backdate_first_write(engine)
        metadata = _ingest_observation(engine, temperature_c=30.0, relative_humidity_pct=70.0)
        metadata["created_at"] = _observation_created_at(engine)
        return metadata


def observation_unchanged(engine: Engine) -> Metadata:
    """The second batch repeats the first one exactly."""
    with _observation_cleanup(engine):
        _ingest_observation(engine, temperature_c=30.0, relative_humidity_pct=70.0)
        return _ingest_observation(engine, temperature_c=30.0, relative_humidity_pct=70.0)


def observation_value_changed(engine: Engine) -> Metadata:
    """The second batch replaces a stored temperature with a different one."""
    with _observation_cleanup(engine):
        _ingest_observation(engine, temperature_c=30.0, relative_humidity_pct=70.0)
        return _ingest_observation(engine, temperature_c=31.5, relative_humidity_pct=70.0)


def forecast_value_changed(engine: Engine) -> Metadata:
    """The same forecast version is fetched again with one point's temperature changed."""
    with _forecast_cleanup(engine):
        _ingest_forecast(engine, (30.0, 31.0))
        return _ingest_forecast(engine, (30.0, 32.0))


def forecast_unchanged(engine: Engine) -> Metadata:
    """The same forecast version is fetched again unchanged."""
    with _forecast_cleanup(engine):
        _ingest_forecast(engine, (30.0, 31.0))
        return _ingest_forecast(engine, (30.0, 31.0))


OVERWRITE_SCENARIOS: dict[str, tuple[Callable[[Engine], Metadata], Metadata]] = {
    "observation-null-filled": (
        observation_null_filled,
        {
            "row_count": 1,
            "overwritten_null_filled_rows": 1,
            "overwritten_value_changed_rows": 0,
            "created_at": FIRST_WRITTEN_AT,
        },
    ),
    "observation-unchanged": (
        observation_unchanged,
        {"row_count": 1, "overwritten_null_filled_rows": 0, "overwritten_value_changed_rows": 0},
    ),
    "observation-value-changed": (
        observation_value_changed,
        {"row_count": 1, "overwritten_null_filled_rows": 0, "overwritten_value_changed_rows": 1},
    ),
    # 兩個產品各兩列，只有三日預報的第二個點氣溫不同。
    "forecast-value-changed": (forecast_value_changed, {"row_count": 4, "overwritten_rows": 1}),
    "forecast-unchanged": (forecast_unchanged, {"row_count": 4, "overwritten_rows": 0}),
}


def _ingest_observation(
    engine: Engine, *, temperature_c: float | None, relative_humidity_pct: float | None
) -> Metadata:
    observation = CWAStationObservation(
        observed_at=OVERWRITE_OBSERVED_AT,
        station_id=OVERWRITE_STATION_ID,
        station_name="overwrite",
        town_code=None,
        temperature_c=temperature_c,
        relative_humidity_pct=relative_humidity_pct,
        air_pressure_hpa=None,
        precipitation_mm=None,
        wind_speed_m_s=None,
        wind_direction_deg=None,
    )
    batch = CWAObservationBatch(
        fetched_at=OVERWRITE_OBSERVED_AT + timedelta(minutes=10),
        missing_station_ids=(),
        raw_payload={},
        observations=(observation,),
    )
    return _materialized_metadata(engine, raw_cwa_station_observation, FixtureCWASource(batch))


def _ingest_forecast(engine: Engine, second_point_temperatures: tuple[float, float]) -> Metadata:
    three_day = _release("F-D0047-089", second_point_temperatures[1])
    weekly = _release("F-D0047-091", second_point_temperatures[0])
    source = FixtureCWASource(forecast_releases={"F-D0047-089": three_day, "F-D0047-091": weekly})
    return _materialized_metadata(engine, raw_cwa_township_forecast, source)


def _release(dataset_id: str, second_point_temperature: float) -> CWAForecastRelease:
    first = _forecast_point(OVERWRITE_ISSUED_AT + timedelta(hours=1), 29.0)
    second = _forecast_point(OVERWRITE_ISSUED_AT + timedelta(hours=2), second_point_temperature)
    return CWAForecastRelease(
        dataset_id=dataset_id,
        issued_at=OVERWRITE_ISSUED_AT,
        source_updated_at=OVERWRITE_ISSUED_AT,
        fetched_at=OVERWRITE_ISSUED_AT + timedelta(minutes=40),
        missing_geocodes=(),
        raw_payload={},
        forecasts=(first, second),
    )


def _forecast_point(valid_at: datetime, temperature_c: float) -> CWATownshipForecast:
    return CWATownshipForecast(
        valid_from=valid_at,
        valid_to=valid_at,
        geocode=OVERWRITE_GEOCODE,
        location_name="overwrite",
        temperature_c=temperature_c,
        dew_point_c=None,
        apparent_temperature_c=None,
        relative_humidity_pct=70.0,
        probability_of_precipitation_pct=None,
        wind_speed_m_s=None,
        wind_direction=None,
    )


def _materialized_metadata(
    engine: Engine, ingestion_asset: AssetsDefinition, source: FixtureCWASource
) -> Metadata:
    repository = TimeSeriesRepository(engine=engine, auto_init=False)
    result = materialize(
        [ingestion_asset], resources={"time_series_repo": repository, CWA_SOURCE: source}
    )
    [materialization] = result.asset_materializations_for_node(ingestion_asset.key.path[-1])
    return {key: entry.value for key, entry in materialization.metadata.items()}


def _backdate_first_write(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE raw_cwa_station_observation SET created_at = :created_at "
                "WHERE station_id = :station_id"
            ),
            {"created_at": to_storage_time(FIRST_WRITTEN_AT), "station_id": OVERWRITE_STATION_ID},
        )


def _observation_created_at(engine: Engine) -> datetime:
    with engine.connect() as connection:
        stored = connection.execute(
            text(
                "SELECT created_at FROM raw_cwa_station_observation WHERE station_id = :station_id"
            ),
            {"station_id": OVERWRITE_STATION_ID},
        ).scalar_one()
    return from_storage_time(stored, column="created_at")


@contextmanager
def _observation_cleanup(engine: Engine) -> Iterator[None]:
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM raw_cwa_station_observation WHERE station_id = :station_id"),
                {"station_id": OVERWRITE_STATION_ID},
            )
            connection.execute(
                text("DELETE FROM raw_cwa_observation_batch WHERE fetched_at = :fetched_at"),
                {"fetched_at": to_storage_time(OVERWRITE_OBSERVED_AT + timedelta(minutes=10))},
            )


@contextmanager
def _forecast_cleanup(engine: Engine) -> Iterator[None]:
    try:
        yield
    finally:
        issued_at = {"issued_at": to_storage_time(OVERWRITE_ISSUED_AT)}
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM raw_cwa_township_forecast WHERE issued_at = :issued_at"),
                issued_at,
            )
            connection.execute(
                text("DELETE FROM raw_cwa_forecast_release WHERE issued_at = :issued_at"),
                issued_at,
            )
