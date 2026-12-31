"""Opt-in integration tests for TimescaleDB repository time semantics."""

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import get_timescale_engine
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.cwa_client import (
    CWALocation,
    CWAObservationBatch,
    CWAStationObservation,
    parse_forecast_release,
)
from shiro_mlops.data.hourly_actual_load import HourWindow
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.repository_utils import deserialize_raw_payload
from shiro_mlops.data.taipower_regional_supply_demand import TaipowerRegionalSupplyDemandSnapshot
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.features.transformers import merge_weather_features
from tests.helpers import (
    FIXTURE_FETCHED_AT,
    regional_supply_demand_snapshots,
    store_regional_snapshots,
)

TIMESCALE_INTEGRATION_URI_ENV = "TIMESCALE_INTEGRATION_URI"


@pytest.fixture
def timescaledb_engine() -> Engine:
    """Connect to an explicitly configured local TimescaleDB instance."""
    uri = os.getenv(TIMESCALE_INTEGRATION_URI_ENV)
    if uri is None:
        pytest.skip(f"Set {TIMESCALE_INTEGRATION_URI_ENV} to run TimescaleDB integration tests.")

    engine = get_timescale_engine(uri)
    with engine.connect() as connection:
        extension_version = connection.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
        ).scalar_one_or_none()
    if extension_version is None:
        engine.dispose()
        pytest.fail("The integration database must have the TimescaleDB extension enabled.")

    yield engine
    engine.dispose()


def test_repository_preserves_taiwan_instant_across_timescaledb_storage_and_queries(
    timescaledb_engine: Engine,
) -> None:
    """Taiwan-local and UTC inputs represent one instant through storage, readback, and merge."""
    run_id = uuid4()
    subject = f"integration-{run_id.hex}"
    station_id = f"it-{run_id.hex[:13]}"
    reference_point = CWALocation(f"Integration-{run_id.hex}", station_id, "63000000")
    # 批次以 fetched_at 為主鍵且 upsert 會覆寫，取遠離實際擷取時刻的唯一瞬間，免得蓋掉本機真實批次。
    fetched_at = datetime(2000, 1, 1, tzinfo=UTC) + timedelta(microseconds=run_id.int % 10**12)
    repository = TimeSeriesRepository(engine=timescaledb_engine, auto_init=False)
    load_store = repository.hourly_actual_load_store
    load_df = pd.DataFrame(
        [{"datetime": "2026-08-20T14:00:00", "load_mw": 38000.0, "known_at": "2026-08-20T15:00:00"}]
    )
    revised_load_df = pd.DataFrame(
        [
            {
                "datetime": "2026-08-20T06:00:00Z",
                "load_mw": 39000.0,
                "known_at": "2026-08-20T07:20:00Z",
            }
        ]
    )
    observation_batch = CWAObservationBatch(
        fetched_at=fetched_at,
        missing_station_ids=(),
        raw_payload={"fixture": "timescaledb-storage-time"},
        observations=(
            CWAStationObservation(
                observed_at=pd.Timestamp("2026-08-20T06:00:00Z"),
                station_id=station_id,
                station_name=reference_point.alias,
                town_code="63000000",
                temperature_c=35.5,
                relative_humidity_pct=55.0,
                air_pressure_hpa=None,
                precipitation_mm=None,
                wind_speed_m_s=None,
                wind_direction_deg=None,
            ),
        ),
    )

    try:
        assert load_store.write(load_df, subject=subject) == 1
        assert load_store.write(revised_load_df, subject=subject) == 1
        assert (
            repository.cwa_weather_store.upsert_cwa_observation_batch(observation_batch).rows == 1
        )

        with timescaledb_engine.connect() as connection:
            stored_load_time = connection.execute(
                text("SELECT time FROM raw_taipower_load WHERE subject = :subject"),
                {"subject": subject},
            ).scalar_one()
            stored_observed_at = connection.execute(
                text(
                    "SELECT observed_at FROM raw_cwa_station_observation "
                    "WHERE station_id = :station_id"
                ),
                {"station_id": station_id},
            ).scalar_one()
        assert pd.Timestamp(stored_load_time) == pd.Timestamp("2026-08-20T06:00:00Z")
        assert pd.Timestamp(stored_observed_at) == pd.Timestamp("2026-08-20T06:00:00Z")

        persisted_load = load_store.series(
            start=datetime(2026, 8, 20, 14, 0),
            end=datetime(2026, 8, 20, 15, 0),
            subject=subject,
            known_by=None,
        )
        persisted_weather = repository.cwa_weather_store.fetch_weather_range(
            start_time="2026-08-20T06:00:00Z",
            end_time="2026-08-20T06:00:00Z",
            reference_point=reference_point,
            known_by=None,
        )

        assert len(persisted_load) == 1
        assert persisted_load.iloc[0]["datetime"] == pd.Timestamp("2026-08-20T14:00:00")
        assert persisted_load.iloc[0]["load_mw"] == pytest.approx(39000.0)
        assert len(persisted_weather) == 1
        assert persisted_weather.iloc[0]["time"] == pd.Timestamp("2026-08-20T14:00:00")
        assert persisted_weather.iloc[0]["location"] == reference_point.alias

        merged = merge_weather_features(
            persisted_load, persisted_weather.rename(columns={"time": "datetime"})
        )
        assert len(merged) == 1
        assert merged.iloc[0]["temperature"] == pytest.approx(35.5)
    finally:
        with timescaledb_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM raw_cwa_station_observation WHERE station_id = :station_id"),
                {"station_id": station_id},
            )
            connection.execute(
                text("DELETE FROM raw_cwa_observation_batch WHERE fetched_at = :fetched_at"),
                {"fetched_at": fetched_at},
            )
            connection.execute(
                text("DELETE FROM raw_taipower_load WHERE subject = :subject"),
                {"subject": subject},
            )


def test_hourly_load_knowledge_time_is_the_same_in_timescaledb_and_sqlite(
    timescaledb_engine: Engine, sqlite_engine: Engine
) -> None:
    """Deriving, then recomputing with a late capture, stores the same rows in both databases."""
    # 逐時負載固定寫入 nationwide；取 2001 年起的唯一一天，免得碰到本機真實資料。
    day = datetime(2001, 1, 1) + timedelta(days=uuid4().int % 3000)
    window = HourWindow(start=day, end=day + timedelta(days=1))
    known_at_hour_end, known_late, known_by_ddl_default = (
        day + timedelta(hours=h) for h in (3, 4, 5)
    )

    def derive(engine: Engine) -> pd.DataFrame:
        store = HourlyActualLoadStore(engine)
        for hour in (known_at_hour_end, known_late):
            _store_samples(engine, hour, known_at=hour + timedelta(minutes=55))
        store.rederive(window, min_samples=4)
        late_slot = known_late + timedelta(minutes=50)
        store_regional_snapshots(
            engine,
            _sample(late_slot, load_wan_kw=1000.3),
            known_at=known_late + timedelta(hours=2, microseconds=250000),
        )
        assert store.recompute_stored(window, min_samples=4).kept_hours == []
        return _stored_load(engine, window)

    delete_day = [
        text("DELETE FROM raw_taipower_load WHERE time >= :start AND time < :end"),
        text(
            "DELETE FROM raw_taipower_regional_supply_demand_snapshot "
            "WHERE source_time >= :start AND source_time < :end"
        ),
    ]
    bounds = {"start": to_storage_time(window.start), "end": to_storage_time(window.end)}
    try:
        in_timescaledb = derive(timescaledb_engine)
        snapshots = TaipowerRegionalSupplyDemandRepository(timescaledb_engine, auto_init=False)
        for minute in range(0, 40, 10):
            slot = known_by_ddl_default + timedelta(minutes=minute)
            snapshots.upsert(_sample(slot), fetched_at=slot)
        with timescaledb_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE raw_taipower_regional_supply_demand_snapshot SET created_at = DEFAULT "
                    "WHERE source_time >= :start AND source_time < :end"
                ),
                {"start": to_storage_time(known_by_ddl_default), "end": bounds["end"]},
            )
        stamped = snapshots.fetch_by_source_time(known_by_ddl_default, window.end)
        HourlyActualLoadStore(timescaledb_engine).rederive(window, min_samples=4)
        with_ddl_default = _stored_load(timescaledb_engine, window)
    finally:
        with timescaledb_engine.begin() as connection:
            for statement in delete_day:
                connection.execute(statement, bounds)

    pd.testing.assert_frame_equal(in_timescaledb, derive(sqlite_engine), check_exact=True)
    assert in_timescaledb["known_at"].tolist() == [
        known_at_hour_end + timedelta(hours=1),
        known_late + timedelta(hours=2, microseconds=250000),
    ]
    assert with_ddl_default["known_at"].iloc[-1] == max(item.known_at for item in stamped)


def _sample(slot: datetime, **changes: float) -> list[TaipowerRegionalSupplyDemandSnapshot]:
    return [
        replace(snapshot, source_time=slot, **changes)
        for snapshot in regional_supply_demand_snapshots(slot)
    ]


def _store_samples(engine: Engine, hour: datetime, *, known_at: datetime) -> None:
    for minute in range(0, 50, 10):
        store_regional_snapshots(
            engine, _sample(hour + timedelta(minutes=minute)), known_at=known_at
        )


def _stored_load(engine: Engine, window: HourWindow) -> pd.DataFrame:
    """The stored rows of ``window``, every instant Taiwan-local."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT time, load_mw, source, created_at FROM raw_taipower_load "
                "WHERE time >= :start AND time < :end ORDER BY time"
            ),
            {"start": to_storage_time(window.start), "end": to_storage_time(window.end)},
        ).all()
    return pd.DataFrame(
        {
            "hour": [from_storage_time(row.time, column="time") for row in rows],
            "load_mw": [row.load_mw for row in rows],
            "source": [row.source for row in rows],
            "known_at": [from_storage_time(row.created_at, column="created_at") for row in rows],
        }
    )


def test_string_raw_payload_round_trips_through_timescaledb_jsonb(
    timescaledb_engine: Engine,
) -> None:
    """XML 預報原始檔寫入 JSONB 後讀回，反序列化得到原字串而非再解碼一次。"""
    source_xml = f"<cwaopendata><Dataset>{uuid4().hex}</Dataset></cwaopendata>"
    release = parse_forecast_release(
        {
            "records": {
                "IssueTime": "2026-08-20T11:00:00+08:00",
                "Update": "2026-08-20T11:20:00+08:00",
                "Locations": [],
            }
        },
        dataset_id="F-D0047-089",
        raw_payload=source_xml,
        fetched_at=FIXTURE_FETCHED_AT,
    )
    repository = TimeSeriesRepository(engine=timescaledb_engine, auto_init=False)
    delete_release = text(
        "DELETE FROM raw_cwa_forecast_release "
        "WHERE dataset_id = :dataset_id AND issued_at = :issued_at"
    )
    release_key = {"dataset_id": "F-D0047-089", "issued_at": pd.Timestamp("2026-08-20T03:00:00Z")}

    try:
        repository.cwa_weather_store.upsert_cwa_forecast_releases([release])
        with timescaledb_engine.connect() as connection:
            stored = connection.execute(
                text(
                    "SELECT raw_payload FROM raw_cwa_forecast_release "
                    "WHERE dataset_id = :dataset_id AND issued_at = :issued_at"
                ),
                release_key,
            ).scalar_one()

        assert deserialize_raw_payload(stored) == source_xml
    finally:
        with timescaledb_engine.begin() as connection:
            connection.execute(delete_release, release_key)
