"""Fetch time (抓取時刻) write scenarios of the ingestion tables, shared across database dialects.

Each scenario empties the ingestion tables first, so it runs on a database of its own. The
expected values are literals, so passing on both dialects means both store the same rows.
"""

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import permutations
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.schema_migrations import MIGRATIONS, apply_schema_migrations
from shiro_mlops.core.storage_time import from_storage_time_or_none, to_storage_time
from shiro_mlops.data.cwa_client import (
    CWAForecastRelease,
    CWAObservationBatch,
    CWAStationObservation,
    CWATownshipForecast,
)
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.data.taipower_supply_demand_repository import TaipowerSupplyDemandRepository
from shiro_mlops.data.taipower_unit_generation import TaipowerUnitGenerationBatch
from shiro_mlops.data.taipower_unit_generation_repository import TaipowerUnitGenerationRepository
from tests.helpers import (
    forecast_release,
    regional_supply_demand_snapshots,
    supply_demand_snapshot,
    township_forecast,
    unit_generation_batch,
)

INGESTION_TABLES = (
    "raw_cwa_observation_batch",
    "raw_cwa_station_observation",
    "raw_cwa_forecast_release",
    "raw_cwa_township_forecast",
    "raw_taipower_supply_demand_snapshot",
    "raw_taipower_regional_supply_demand_snapshot",
    "raw_taipower_unit_generation_batch",
    "raw_taipower_unit_generation_snapshot",
)

SLOT = datetime(2026, 9, 5, 17, 30)
FIRST = datetime(2026, 9, 5, 17, 30, 4)
SECOND = datetime(2026, 9, 5, 17, 31, 0, 250000)
THIRD = datetime(2026, 9, 5, 17, 32)
FETCH_TIMES = (FIRST, SECOND, THIRD)

MIGRATIONS_BEFORE_ROW_FETCH_TIMES = tuple(
    migration for migration in MIGRATIONS if migration.id < "0013_add_row_fetch_times"
)

Rows = list[dict[str, Any]]
Write = Callable[[Engine], Any]


def observation(temperature_c: float | None, humidity: float | None) -> CWAStationObservation:
    return CWAStationObservation(
        observed_at=SLOT,
        station_id="466920",
        station_name="臺北",
        town_code="63000050",
        temperature_c=temperature_c,
        relative_humidity_pct=humidity,
        air_pressure_hpa=None,
        precipitation_mm=None,
        wind_speed_m_s=None,
        wind_direction_deg=None,
    )


def observation_batch(
    fetched_at: datetime, *observations: CWAStationObservation
) -> CWAObservationBatch:
    return CWAObservationBatch(
        fetched_at=fetched_at,
        missing_station_ids=(),
        raw_payload={"fetched": fetched_at.isoformat()},
        observations=observations,
    )


def write_observations(
    fetched_at: datetime, *observations: CWAStationObservation
) -> Callable[[Engine], Any]:
    batch = observation_batch(fetched_at, *observations)
    return lambda engine: CWAWeatherStore(engine).upsert_cwa_observation_batch(batch)


def _clear(engine: Engine) -> None:
    with engine.begin() as connection:
        for table in INGESTION_TABLES:
            connection.execute(text(f"DELETE FROM {table}"))


def stored_rows(engine: Engine, table: str) -> Rows:
    """Every column of every row, in primary key order, with instants as Taiwan-local time."""
    inspector = inspect(engine)
    instants = {
        column["name"]
        for column in inspector.get_columns(table)
        if "TIMESTAMP" in str(column["type"]).upper()
    }
    key = ", ".join(inspector.get_pk_constraint(table)["constrained_columns"])
    with engine.connect() as connection:
        rows = connection.execute(text(f"SELECT * FROM {table} ORDER BY {key}")).mappings().all()
    return [
        {
            name: from_storage_time_or_none(value) if name in instants else value
            for name, value in row.items()
        }
        for row in rows
    ]


def _rows_after(engine: Engine, writes: Sequence[Write]) -> dict[str, Rows]:
    _clear(engine)
    for write in writes:
        write(engine)
    return {table: stored_rows(engine, table) for table in INGESTION_TABLES}


def rows_after_any_order(engine: Engine, writes: Sequence[Write]) -> dict[str, Rows]:
    """The rows the writes leave, after asserting that every order of them leaves the same ones."""
    expected = _rows_after(engine, writes)
    for order in permutations(range(len(writes))):
        assert _rows_after(engine, [writes[index] for index in order]) == expected, order
    return expected


def _columns(rows: Rows, *names: str) -> list[tuple]:
    return [tuple(row[name] for name in names) for row in rows]


def an_empty_reading_between_two_values_leaves_the_latest_value(engine: Engine) -> None:
    """20, then empty, then 21 in any order is 21; the row's own fetch time cannot tell."""
    rows = rows_after_any_order(
        engine,
        [
            write_observations(FIRST, observation(20.0, 60.0)),
            write_observations(THIRD, observation(None, None)),
            write_observations(SECOND, observation(21.0, 61.0)),
        ],
    )["raw_cwa_station_observation"]

    assert _columns(rows, "temperature_c", "relative_humidity_pct", "fetched_at", "created_at") == [
        (21.0, 61.0, THIRD, FIRST)
    ]
    assert _columns(rows, "temperature_c_fetched_at", "relative_humidity_pct_fetched_at") == [
        (SECOND, SECOND)
    ]


def each_reading_takes_its_own_latest_value(engine: Engine) -> None:
    """Temperature and humidity last had a value in different responses; the rest is the last one's."""
    rows = rows_after_any_order(
        engine,
        [
            write_observations(FIRST, replace(observation(20.0, 60.0), wind_speed_m_s=1.0)),
            write_observations(SECOND, replace(observation(21.0, None), wind_speed_m_s=2.0)),
            write_observations(THIRD, observation(None, None)),
        ],
    )["raw_cwa_station_observation"]

    assert _columns(rows, "temperature_c", "relative_humidity_pct", "wind_speed_m_s") == [
        (21.0, 60.0, None)
    ]


def observation_batches_keep_one_header_per_fetch(engine: Engine) -> None:
    other_station = replace(observation(25.0, 65.0), station_id="467490")
    tables = rows_after_any_order(
        engine,
        [
            write_observations(FIRST, observation(20.0, 60.0), other_station),
            write_observations(SECOND, observation(21.0, 61.0)),
            write_observations(THIRD, observation(22.0, 62.0)),
        ],
    )

    headers = tables["raw_cwa_observation_batch"]
    assert _columns(headers, "fetched_at", "created_at") == [(at, at) for at in FETCH_TIMES]
    assert _columns(
        tables["raw_cwa_station_observation"],
        "station_id",
        "temperature_c",
        "fetched_at",
        "created_at",
    ) == [("466920", 22.0, THIRD, FIRST), ("467490", 25.0, FIRST, FIRST)]


def _forecast(fetched_at: datetime, *points: CWATownshipForecast) -> CWAForecastRelease:
    return replace(
        forecast_release(SLOT, points, raw_payload={"fetched": fetched_at.isoformat()}),
        fetched_at=fetched_at,
        missing_geocodes=() if len(points) == 2 else ("63000060",),
    )


def _write_forecast(fetched_at: datetime, *points: CWATownshipForecast) -> Write:
    release = _forecast(fetched_at, *points)
    return lambda engine: CWAWeatherStore(engine).upsert_cwa_forecast_releases([release])


def forecast_versions_hold_their_last_fetch(engine: Engine) -> None:
    """The last fetch emptied a value, which it does here, and lost a township, whose row stays."""
    valid = SLOT + timedelta(hours=1)
    other_township = replace(township_forecast(valid, 30.0), geocode="63000060")
    tables = rows_after_any_order(
        engine,
        [
            _write_forecast(FIRST, township_forecast(valid, 20.0, relative_humidity_pct=70.0)),
            _write_forecast(
                SECOND, township_forecast(valid, 21.0, relative_humidity_pct=71.0), other_township
            ),
            _write_forecast(THIRD, township_forecast(valid, 22.0)),
        ],
    )

    [header] = tables["raw_cwa_forecast_release"]
    assert (header["fetched_at"], header["created_at"]) == (THIRD, FIRST)
    assert THIRD.isoformat() in header["raw_payload"]
    assert "63000060" in header["missing_geocodes"]
    assert _columns(
        tables["raw_cwa_township_forecast"],
        "geocode",
        "temperature_c",
        "relative_humidity_pct",
        "fetched_at",
        "created_at",
    ) == [("63000050", 22.0, None, THIRD, FIRST), ("63000060", 30.0, None, SECOND, SECOND)]


def _write_supply_demand(fetched_at: datetime, load: float) -> Write:
    snapshot = replace(
        supply_demand_snapshot(SLOT),
        curr_load_wan_kw=load,
        fore_peak_resv_indicator=None if fetched_at == THIRD else "G",
        raw_payload={"fetched": fetched_at.isoformat()},
    )
    return lambda engine: TaipowerSupplyDemandRepository(engine, auto_init=False).upsert(
        snapshot, fetched_at=fetched_at
    )


def supply_demand_snapshots_hold_their_last_fetch(engine: Engine) -> None:
    tables = rows_after_any_order(
        engine,
        [
            _write_supply_demand(at, load)
            for at, load in zip(FETCH_TIMES, (3100.0, 3200.0, 3300.0), strict=True)
        ],
    )

    [row] = tables["raw_taipower_supply_demand_snapshot"]
    assert (row["curr_load_wan_kw"], row["fore_peak_resv_indicator"]) == (3300.0, None)
    assert (row["fetched_at"], row["created_at"]) == (THIRD, FIRST)
    assert THIRD.isoformat() in row["raw_payload"]


def _write_regions(fetched_at: datetime, loads: dict[str, float]) -> Write:
    snapshots = [
        replace(
            snapshot,
            load_wan_kw=loads[snapshot.region],
            raw_payload={"fetched": fetched_at.isoformat()},
        )
        for snapshot in regional_supply_demand_snapshots(SLOT)
        if snapshot.region in loads
    ]
    return lambda engine: TaipowerRegionalSupplyDemandRepository(engine, auto_init=False).upsert(
        snapshots, fetched_at=fetched_at
    )


def regional_snapshots_hold_their_last_fetch(engine: Engine) -> None:
    tables = rows_after_any_order(
        engine,
        [
            _write_regions(FIRST, {"北部": 1000.0, "東部": 40.0}),
            _write_regions(SECOND, {"北部": 1001.0}),
            _write_regions(THIRD, {"北部": 1002.0, "南部": 900.0}),
        ],
    )

    rows = tables["raw_taipower_regional_supply_demand_snapshot"]
    assert {
        row["region"]: (row["load_wan_kw"], row["fetched_at"], row["created_at"]) for row in rows
    } == {
        "北部": (1002.0, THIRD, FIRST),
        "南部": (900.0, THIRD, THIRD),
        "東部": (40.0, FIRST, FIRST),
    }


def unit_batch(
    fetched_at: datetime, generation_mw: dict[str, float]
) -> TaipowerUnitGenerationBatch:
    seed = unit_generation_batch(SLOT).snapshots[0]
    return TaipowerUnitGenerationBatch(
        observed_at=SLOT,
        raw_payload={"fetched": fetched_at.isoformat()},
        snapshots=tuple(
            replace(seed, unit_name=name, net_generation_mw=value)
            for name, value in generation_mw.items()
        ),
    )


def _write_units(fetched_at: datetime, generation_mw: dict[str, float]) -> Write:
    batch = unit_batch(fetched_at, generation_mw)
    return lambda engine: TaipowerUnitGenerationRepository(engine, auto_init=False).upsert(
        batch, fetched_at=fetched_at
    )


def a_unit_missing_from_the_last_fetch_keeps_its_last_row(engine: Engine) -> None:
    """Unit B is in the first two responses only, so it keeps the second one's row."""
    tables = rows_after_any_order(
        engine,
        [
            _write_units(FIRST, {"A": 10.0, "B": 20.0}),
            _write_units(SECOND, {"A": 11.0, "B": 21.0}),
            _write_units(THIRD, {"A": 12.0}),
        ],
    )

    [header] = tables["raw_taipower_unit_generation_batch"]
    assert THIRD.isoformat() in header["raw_payload"]
    assert (header["fetched_at"], header["created_at"]) == (THIRD, FIRST)
    assert _columns(
        tables["raw_taipower_unit_generation_snapshot"],
        "unit_name",
        "net_generation_mw",
        "fetched_at",
        "created_at",
    ) == [("A", 12.0, THIRD, FIRST), ("B", 21.0, SECOND, FIRST)]


# 每張擷取資料表一份：同一抓取時刻的回應，以及同一回應改以修正後的解析寫入的值。
_SAME_FETCH_WRITES: dict[str, tuple[Write, Write, str, Any]] = {
    "raw_cwa_station_observation": (
        write_observations(FIRST, observation(20.0, 60.0)),
        write_observations(FIRST, observation(20.5, 60.0)),
        "temperature_c",
        20.5,
    ),
    "raw_cwa_observation_batch": (
        write_observations(FIRST, observation(20.0, 60.0)),
        lambda engine: CWAWeatherStore(engine).upsert_cwa_observation_batch(
            CWAObservationBatch(FIRST, ("467490",), {}, ())
        ),
        "missing_station_ids",
        '["467490"]',
    ),
    "raw_cwa_forecast_release": (
        _write_forecast(FIRST, township_forecast(SLOT, 20.0), township_forecast(THIRD, 20.0)),
        _write_forecast(FIRST, township_forecast(SLOT, 20.5)),
        "missing_geocodes",
        '["63000060"]',
    ),
    "raw_cwa_township_forecast": (
        _write_forecast(FIRST, township_forecast(SLOT, 20.0)),
        _write_forecast(FIRST, township_forecast(SLOT, 20.5)),
        "temperature_c",
        20.5,
    ),
    "raw_taipower_supply_demand_snapshot": (
        _write_supply_demand(FIRST, 3100.0),
        _write_supply_demand(FIRST, 3100.5),
        "curr_load_wan_kw",
        3100.5,
    ),
    "raw_taipower_regional_supply_demand_snapshot": (
        _write_regions(FIRST, {"北部": 1000.0}),
        _write_regions(FIRST, {"北部": 1000.5}),
        "load_wan_kw",
        1000.5,
    ),
    "raw_taipower_unit_generation_batch": (
        _write_units(FIRST, {"A": 10.0}),
        lambda engine: TaipowerUnitGenerationRepository(engine, auto_init=False).upsert(
            replace(unit_batch(FIRST, {"A": 10.0}), raw_payload={}), fetched_at=FIRST
        ),
        "raw_payload",
        "{}",
    ),
    "raw_taipower_unit_generation_snapshot": (
        _write_units(FIRST, {"A": 10.0}),
        _write_units(FIRST, {"A": 10.5}),
        "net_generation_mw",
        10.5,
    ),
}


def the_same_response_twice_is_once_and_its_corrected_parse_takes_effect(engine: Engine) -> None:
    for table, (write, corrected, column, value) in _SAME_FETCH_WRITES.items():
        once = _rows_after(engine, [write])
        assert _rows_after(engine, [write, write]) == once, table

        row = _rows_after(engine, [write, corrected])[table][0]
        assert (row[column], row["created_at"]) == (value, FIRST), table


def rows_without_a_fetch_time_yield_to_any_write(engine: Engine) -> None:
    """Rows stored before migration 0013: their values are the oldest, their knowledge time stays."""
    known_at = SLOT + timedelta(minutes=1)
    writes = {
        "raw_cwa_station_observation": lambda at, value: write_observations(
            at, observation(value, 60.0)
        ),
        "raw_cwa_township_forecast": lambda at, value: _write_forecast(
            at, township_forecast(SLOT, value)
        ),
        "raw_taipower_supply_demand_snapshot": _write_supply_demand,
        "raw_taipower_regional_supply_demand_snapshot": lambda at, value: _write_regions(
            at, {"北部": value}
        ),
        "raw_taipower_unit_generation_snapshot": lambda at, value: _write_units(at, {"A": value}),
        "raw_taipower_unit_generation_batch": lambda at, value: _write_units(at, {"A": value}),
    }
    value_columns = {
        "raw_cwa_station_observation": "temperature_c",
        "raw_cwa_township_forecast": "temperature_c",
        "raw_taipower_supply_demand_snapshot": "curr_load_wan_kw",
        "raw_taipower_regional_supply_demand_snapshot": "load_wan_kw",
        "raw_taipower_unit_generation_snapshot": "net_generation_mw",
    }
    for table, write in writes.items():
        for fetched_at, expected_known_at in ((THIRD, known_at), (FIRST, FIRST)):
            _clear(engine)
            write(SECOND, 10.0)(engine)
            _forget_fetch_times(engine, table, known_at)

            write(fetched_at, 11.0)(engine)

            [row] = stored_rows(engine, table)
            assert (row["fetched_at"], row["created_at"]) == (fetched_at, expected_known_at), table
            if table in value_columns:
                assert row[value_columns[table]] == 11.0, table
            else:
                assert fetched_at.isoformat() in row["raw_payload"], table


def _forget_fetch_times(engine: Engine, table: str, known_at: datetime) -> None:
    """Make ``table``'s rows look as they did before migration 0013, first written at ``known_at``."""
    fetch_times = [
        column["name"]
        for column in inspect(engine).get_columns(table)
        if column["name"].endswith("fetched_at")
    ]
    nulls = ", ".join(f"{column} = NULL" for column in fetch_times)
    with engine.begin() as connection:
        connection.execute(
            text(f"UPDATE {table} SET {nulls}, created_at = :known_at"),
            {"known_at": to_storage_time(known_at)},
        )


def an_empty_reading_keeps_a_value_without_a_fetch_time(engine: Engine) -> None:
    _clear(engine)
    write_observations(FIRST, observation(20.0, 60.0))(engine)
    _forget_fetch_times(engine, "raw_cwa_station_observation", FIRST)

    write_observations(SECOND, observation(None, 61.0))(engine)

    rows = stored_rows(engine, "raw_cwa_station_observation")
    assert _columns(rows, "temperature_c", "temperature_c_fetched_at") == [(20.0, None)]
    assert _columns(rows, "relative_humidity_pct", "relative_humidity_pct_fetched_at") == [
        (61.0, SECOND)
    ]


def a_late_arriving_older_response_counts_no_overwrite(engine: Engine) -> None:
    """The counts say what a write changed: nothing, or only the reading it is the first to have."""
    _clear(engine)
    write_observations(SECOND, observation(21.0, None))(engine)
    stale = write_observations(FIRST, observation(20.0, 60.0))(engine)
    assert (stale.rows, stale.null_filled_rows, stale.value_changed_rows) == (1, 1, 0)
    repeated = write_observations(FIRST, observation(19.0, 60.0))(engine)
    assert (repeated.null_filled_rows, repeated.value_changed_rows) == (0, 0)

    _write_forecast(SECOND, township_forecast(SLOT, 21.0))(engine)
    late = _write_forecast(FIRST, township_forecast(SLOT, 20.0))(engine)
    assert (late.rows, late.overwritten_rows) == (1, 0)


def a_row_older_than_the_migration_keeps_its_knowledge_time(engine: Engine) -> None:
    """``engine`` holds the baseline DDL only; the row is stored before 0013 adds its fetch times."""
    known_at = SLOT + timedelta(minutes=1)
    apply_schema_migrations(engine, migrations=MIGRATIONS_BEFORE_ROW_FETCH_TIMES)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_cwa_station_observation "
                "(observed_at, station_id, temperature_c, relative_humidity_pct, created_at) "
                "VALUES (:observed_at, '466920', 20.0, 60.0, :known_at)"
            ),
            {"observed_at": to_storage_time(SLOT), "known_at": to_storage_time(known_at)},
        )

    ensure_timescale_hypertables(engine)
    ensure_timescale_hypertables(engine)

    fetch_times = ("fetched_at", "temperature_c_fetched_at", "relative_humidity_pct_fetched_at")
    [migrated] = stored_rows(engine, "raw_cwa_station_observation")
    assert [migrated[column] for column in fetch_times] == [None, None, None]
    assert (migrated["temperature_c"], migrated["created_at"]) == (20.0, known_at)

    write_observations(THIRD, observation(21.0, None))(engine)

    [row] = stored_rows(engine, "raw_cwa_station_observation")
    assert [row[column] for column in fetch_times] == [THIRD, THIRD, None]
    assert (row["temperature_c"], row["relative_humidity_pct"]) == (21.0, 60.0)
    assert row["created_at"] == known_at


SCENARIOS: dict[str, Callable[[Engine], None]] = {
    scenario.__name__: scenario
    for scenario in (
        an_empty_reading_between_two_values_leaves_the_latest_value,
        each_reading_takes_its_own_latest_value,
        observation_batches_keep_one_header_per_fetch,
        forecast_versions_hold_their_last_fetch,
        supply_demand_snapshots_hold_their_last_fetch,
        regional_snapshots_hold_their_last_fetch,
        a_unit_missing_from_the_last_fetch_keeps_its_last_row,
        the_same_response_twice_is_once_and_its_corrected_parse_takes_effect,
        rows_without_a_fetch_time_yield_to_any_write,
        an_empty_reading_keeps_a_value_without_a_fetch_time,
        a_late_arriving_older_response_counts_no_overwrite,
    )
}
