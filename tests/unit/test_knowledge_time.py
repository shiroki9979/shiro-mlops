"""Knowledge time (知悉時間, ADR-0018 §2.1): a prediction input is known at T when its ``created_at`` is not after T."""

import inspect
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time
from shiro_mlops.data.cwa_client import CWALocation, CWAObservationBatch, CWAStationObservation
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load import HourWindow
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore, HourlyLoadObservation
from tests.helpers import (
    forecast_release,
    regional_supply_demand_snapshots,
    store_regional_snapshots,
    township_forecast,
)

T = datetime(2026, 8, 20, 11, 0)
BEFORE_T = datetime(2026, 8, 20, 10, 5)
AFTER_T = datetime(2026, 8, 20, 11, 20)
# 區域 fixture 四區用電加總 3254.0 萬瓩，即 32540 MW。
FIXTURE_TOTAL_MW = 32540.0
TAIPEI = CWALocation("Taipei", "466920", "63000050")


def _at(instant: datetime) -> Callable[[], datetime]:
    return lambda: instant


def _weather_store(engine: Engine, written_at: datetime) -> CWAWeatherStore:
    return CWAWeatherStore(engine, clock=_at(written_at))


def _observation(observed_at: datetime, temperature_c: float | None) -> CWAStationObservation:
    return CWAStationObservation(
        observed_at=pd.Timestamp(observed_at),
        station_id=TAIPEI.station_id,
        station_name=TAIPEI.alias,
        town_code=TAIPEI.geocode,
        temperature_c=temperature_c,
        relative_humidity_pct=70.0,
        air_pressure_hpa=None,
        precipitation_mm=None,
        wind_speed_m_s=None,
        wind_direction_deg=None,
    )


def _observation_batch(
    fetched_at: datetime, *observations: CWAStationObservation
) -> CWAObservationBatch:
    return CWAObservationBatch(
        fetched_at=fetched_at,
        missing_station_ids=(),
        raw_payload={"fixture": "knowledge-time"},
        observations=observations,
    )


@pytest.fixture
def load_derived_after_t(sqlite_engine: Engine) -> HourlyActualLoadStore:
    """Both hours derived days after T: 09:00 from samples known by T, 10:00 with one known after T."""
    for minute in range(0, 60, 10):
        _store_regional_sample(sqlite_engine, datetime(2026, 8, 20, 9, minute), known_at=BEFORE_T)
        _store_regional_sample(
            sqlite_engine,
            datetime(2026, 8, 20, 10, minute),
            known_at=AFTER_T if minute == 50 else BEFORE_T,
        )
    store = HourlyActualLoadStore(sqlite_engine)
    window = HourWindow(start=datetime(2026, 8, 20), end=datetime(2026, 8, 21))
    store.rederive(window, min_samples=4)
    return store


def _store_regional_sample(engine: Engine, slot: datetime, *, known_at: datetime) -> None:
    snapshots = [
        replace(snapshot, source_time=slot) for snapshot in regional_supply_demand_snapshots(slot)
    ]
    store_regional_snapshots(engine, snapshots, known_at=known_at)


def test_the_load_anchor_known_by_t_excludes_an_hour_with_a_sample_known_after_t(
    load_derived_after_t: HourlyActualLoadStore,
) -> None:
    latest = load_derived_after_t.latest_observation(T, known_by=T)

    assert latest == HourlyLoadObservation(hour=datetime(2026, 8, 20, 9), load_mw=FIXTURE_TOTAL_MW)


def test_load_history_known_by_t_holds_the_hours_known_then_however_late_they_were_derived(
    load_derived_after_t: HourlyActualLoadStore,
) -> None:
    history = load_derived_after_t.series(start=datetime(2026, 8, 20, 9), end=T, known_by=T)

    assert history["datetime"].tolist() == [pd.Timestamp("2026-08-20 09:00")]


def test_load_read_without_a_knowledge_time_takes_every_hour(
    load_derived_after_t: HourlyActualLoadStore,
) -> None:
    history = load_derived_after_t.series(start=datetime(2026, 8, 20, 9), end=T, known_by=None)

    assert history["datetime"].tolist() == [
        pd.Timestamp("2026-08-20 09:00"),
        pd.Timestamp("2026-08-20 10:00"),
    ]


def test_forecast_rows_known_by_t_exclude_a_late_version_and_a_late_township_row(
    sqlite_engine: Engine,
) -> None:
    valid = datetime(2026, 8, 20, 12)
    early_issue, late_issue = datetime(2026, 8, 20, 5), datetime(2026, 8, 20, 6)
    late_township = replace(township_forecast(valid, 25.0), geocode="63000060")
    _weather_store(sqlite_engine, BEFORE_T).upsert_cwa_forecast_releases(
        [forecast_release(early_issue, (township_forecast(valid, 20.0),))]
    )
    _weather_store(sqlite_engine, AFTER_T).upsert_cwa_forecast_releases(
        [
            forecast_release(late_issue, (township_forecast(valid, 30.0),)),
            forecast_release(early_issue, (township_forecast(valid, 20.0), late_township)),
        ]
    )

    known = CWAWeatherStore(sqlite_engine).fetch_cwa_forecast_rows(known_by=T)

    assert known[["issued_at", "geocode", "temperature_c"]].to_dict("records") == [
        {"issued_at": pd.Timestamp(early_issue), "geocode": "63000050", "temperature_c": 20.0}
    ]


def test_the_interpolation_endpoint_known_by_t_is_the_nearest_point_known_by_t(
    sqlite_engine: Engine,
) -> None:
    issued = datetime(2026, 8, 20, 5)
    known_point, late_point = datetime(2026, 8, 20, 9), datetime(2026, 8, 20, 10)
    _weather_store(sqlite_engine, BEFORE_T).upsert_cwa_forecast_releases(
        [forecast_release(issued, (township_forecast(known_point, 20.0),))]
    )
    _weather_store(sqlite_engine, AFTER_T).upsert_cwa_forecast_releases(
        [forecast_release(issued, (township_forecast(late_point, 21.0),))]
    )

    rows = CWAWeatherStore(sqlite_engine).fetch_cwa_forecast_rows(
        valid_start=datetime(2026, 8, 20, 10, 30),
        valid_end=datetime(2026, 8, 20, 12),
        include_adjacent_points=True,
        known_by=T,
    )

    assert rows["valid_from"].tolist() == [pd.Timestamp(known_point)]


def test_station_observations_known_by_t_exclude_a_row_written_after_t(
    sqlite_engine: Engine,
) -> None:
    on_time, late = datetime(2026, 8, 20, 10), datetime(2026, 8, 20, 10, 50)
    _weather_store(sqlite_engine, BEFORE_T).upsert_cwa_observation_batch(
        _observation_batch(BEFORE_T, _observation(on_time, 30.0))
    )
    _weather_store(sqlite_engine, AFTER_T).upsert_cwa_observation_batch(
        _observation_batch(AFTER_T, _observation(late, 31.0))
    )
    store = CWAWeatherStore(sqlite_engine)

    known = store.fetch_cwa_station_observations(known_by=T)
    weather = store.fetch_weather_range(reference_point=TAIPEI, known_by=T)

    assert known["observed_at"].tolist() == [pd.Timestamp(on_time)]
    assert weather["time"].tolist() == [pd.Timestamp(on_time)]


@pytest.mark.parametrize(
    "known_by_read",
    [
        HourlyActualLoadStore.latest_observation,
        HourlyActualLoadStore.series,
        CWAWeatherStore.fetch_cwa_forecast_rows,
        CWAWeatherStore.fetch_cwa_station_observations,
        CWAWeatherStore.fetch_weather_range,
    ],
)
def test_every_prediction_input_read_requires_a_knowledge_time(known_by_read: Callable) -> None:
    """No default: a caller that omits ``known_by`` fails the type check, not silently reads all."""
    parameter = inspect.signature(known_by_read).parameters["known_by"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def _created_at(engine: Engine, table: str) -> list[datetime]:
    with engine.connect() as conn:
        stored = conn.execute(text(f"SELECT created_at FROM {table}")).scalars().all()
    return [from_storage_time(value, column="created_at") for value in stored]


def _write_observation(engine: Engine, written_at: datetime, *, revised: bool) -> None:
    """The revision fills a temperature the first batch left empty."""
    observation = _observation(datetime(2026, 8, 20, 10), 30.0 if revised else None)
    _weather_store(engine, written_at).upsert_cwa_observation_batch(
        _observation_batch(written_at, observation)
    )


def _write_forecast(engine: Engine, written_at: datetime, *, revised: bool) -> None:
    """The hourly run fetches the current version again until the next one is issued."""
    forecasts = (township_forecast(datetime(2026, 8, 20, 12), 21.0 if revised else 20.0),)
    _weather_store(engine, written_at).upsert_cwa_forecast_releases(
        [forecast_release(datetime(2026, 8, 20, 5), forecasts)]
    )


@pytest.mark.parametrize(
    ("table", "write"),
    [
        ("raw_cwa_station_observation", _write_observation),
        ("raw_cwa_forecast_release", _write_forecast),
        ("raw_cwa_township_forecast", _write_forecast),
    ],
)
def test_overwriting_a_row_keeps_the_knowledge_time_of_its_first_write(
    sqlite_engine: Engine, table: str, write: Callable[..., None]
) -> None:
    write(sqlite_engine, BEFORE_T, revised=False)
    write(sqlite_engine, AFTER_T, revised=True)

    assert _created_at(sqlite_engine, table) == [BEFORE_T]


def test_the_first_forecast_known_at_is_the_earliest_write_of_any_forecast_version(
    sqlite_engine: Engine,
) -> None:
    """Standard backtests start once the store holds a forecast version (ADR-0018 §3)."""
    valid = datetime(2026, 8, 20, 12)
    assert CWAWeatherStore(sqlite_engine).first_forecast_known_at() is None
    _weather_store(sqlite_engine, AFTER_T).upsert_cwa_forecast_releases(
        [forecast_release(datetime(2026, 8, 20, 6), (township_forecast(valid, 30.0),))]
    )
    _weather_store(sqlite_engine, BEFORE_T).upsert_cwa_forecast_releases(
        [forecast_release(datetime(2026, 8, 20, 5), (township_forecast(valid, 20.0),))]
    )

    assert CWAWeatherStore(sqlite_engine).first_forecast_known_at() == BEFORE_T
