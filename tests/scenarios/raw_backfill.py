"""Backfill scenarios (ADR-0021 §2.10), shared across database dialects.

Each scenario runs on an empty, migrated database of its own.
"""

import gzip
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from sqlalchemy.engine import Engine

from shiro_mlops import __version__
from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.raw_backfill.audit import Audit, audit_rows
from shiro_mlops.raw_backfill.rebuild import RebuiltObject, reading, rebuild_objects
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.object_sources import LocalDirectory
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from shiro_mlops.raw_responses.objects import Origin
from tests.backfill_rows import BROKEN_ROWS, empty_ingestion_tables, execute, ingest, ingest_history
from tests.raw_import_objects import (
    FORECAST_089,
    LOCATIONS,
    OBSERVATIONS,
    REGIONS,
    SOURCES,
    SUPPLY_DEMAND,
    T0,
    UNITS,
    forecasts,
    observations,
    raw_object,
    supply_demand,
    units,
)
from tests.scenarios.fetch_time import INGESTION_TABLES, stored_rows
from tests.scenarios.nullable_payload import WHOLE_RESPONSE_TABLES


def rebuilt(engine: Engine) -> list[RebuiltObject]:
    """Every object, after asserting that no row has a problem."""
    with reading(engine) as conn:
        items = list(rebuild_objects(conn))
    assert [item for item in items if not isinstance(item, RebuiltObject)] == []
    return [item for item in items if isinstance(item, RebuiltObject)]


def a_snapshot_keeps_its_slot_and_is_fetched_when_first_stored(engine: Engine) -> None:
    slot = datetime(2026, 12, 20, 0, 50, tzinfo=UTC)
    ingest(engine, supply_demand(T0), slot=slot)
    ingest(engine, supply_demand(T0 + timedelta(minutes=1)), slot=slot)

    [item] = rebuilt(engine)

    metadata = item.obj.metadata
    assert (metadata.source, metadata.fetched_at, metadata.slot) == (SUPPLY_DEMAND, T0, slot)
    assert (metadata.origin, metadata.code_version) == (Origin.BACKFILL, __version__)
    assert metadata.original_fetched_at is None


def importing_the_objects_gives_the_same_rows(engine: Engine) -> None:
    ingest_history(engine)
    with TemporaryDirectory() as directory:
        for item in rebuilt(engine):
            LocalDirectoryDestination(Path(directory) / "raw").put(item.obj)
        imported = get_timescale_engine(f"sqlite:///{directory}/imported.db")
        ensure_timescale_hypertables(imported)

        report = import_raw_responses(
            imported, LocalDirectory(Path(directory) / "raw"), locations=LOCATIONS
        )

        assert report.all_verified
        for table in INGESTION_TABLES:
            expected = _comparable_rows(engine, table)
            assert len(expected) >= 2, table
            assert _comparable_rows(imported, table) == expected, table
        imported.dispose()


def _comparable_rows(engine: Engine, table: str) -> list[dict[str, Any]]:
    """The rows without the columns a backfill may change, in one form for both dialects."""
    changed = {"raw_payload"} if table in WHOLE_RESPONSE_TABLES else set()
    if table == "raw_taipower_unit_generation_batch":
        changed.add("created_at")
    return [
        {
            name: json.loads(value)
            if name == "raw_payload"
            else str(value)
            if isinstance(value, date) and not isinstance(value, datetime)
            else value
            for name, value in row.items()
            if name not in changed and not name.endswith("fetched_at")
        }
        for row in stored_rows(engine, table)
    ]


def the_history_has_every_way_rows_differ_from_their_response(engine: Engine) -> None:
    """Guards the round trip: without these rows it would pass on data too tame to prove much."""
    ingest_history(engine)

    [kept] = [
        row
        for row in stored_rows(engine, "raw_cwa_station_observation")
        if row["station_id"] == "466920"
    ]
    first_version = stored_rows(engine, "raw_cwa_forecast_release")[0]
    header = stored_rows(engine, "raw_taipower_unit_generation_batch")[0]
    unit = stored_rows(engine, "raw_taipower_unit_generation_snapshot")[0]
    assert kept["temperature_c"] == 20.0
    assert first_version["fetched_at"] - first_version["created_at"] == timedelta(hours=1)
    assert header["created_at"] - unit["created_at"] > timedelta(days=3)
    assert unit["created_at"] - unit["observed_at"] > timedelta(minutes=10)


def units_are_fetched_when_the_first_unit_row_was_stored(engine: Engine) -> None:
    slot = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
    ingest(engine, units(T0, {"A": "10", "B": "20"}))
    ingest(engine, units(T0 + timedelta(minutes=2), {"A": "11", "B": "21"}), slot=slot)
    execute(
        engine,
        "UPDATE raw_taipower_unit_generation_snapshot SET source_time = observed_at",
        "UPDATE raw_taipower_unit_generation_snapshot "
        "SET created_at = '2026-12-20 01:00:07+00:00' WHERE unit_name = 'A'",
        "UPDATE raw_taipower_unit_generation_batch SET created_at = '2026-12-24 03:00:00+00:00'",
    )

    [item] = rebuilt(engine)

    assert (item.obj.metadata.source, item.obj.metadata.fetched_at) == (UNITS, T0)
    assert item.obj.metadata.slot == slot
    assert json.loads(gzip.decompress(item.obj.body))["aaData"][0]["淨發電量(MW)"] == "11"


def cwa_objects_keep_the_original_fetch_time_in_their_metadata(engine: Engine) -> None:
    again = T0 + timedelta(hours=3, microseconds=5)
    ingest(engine, forecasts(T0, {"63000000": "20"}), forecasts(again, {"63000000": "21"}))
    ingest(engine, observations(T0, {"466920": "20.0"}))

    observation, forecast = rebuilt(engine)

    assert (observation.obj.metadata.source, forecast.obj.metadata.source) == (
        OBSERVATIONS,
        FORECAST_089,
    )
    assert observation.obj.metadata.original_fetched_at == T0
    assert forecast.obj.metadata.fetched_at == T0
    assert forecast.obj.metadata.original_fetched_at == again
    assert observation.obj.metadata.slot is None and forecast.obj.metadata.slot is None
    assert gzip.decompress(forecast.obj.body) == gzip.decompress(
        forecasts(again, {"63000000": "21"}).body
    )


def rebuilt_bytes_are_fixed(engine: Engine) -> None:
    """Literal bytes, so passing on both dialects means both databases give the same object."""
    document = (
        '{"records": [{"curr_load": "3000.0", "curr_util_rate": "80.5"}], "z": [1e16, -0.0, '
        '1.50, 7, 1.5e-7, 1.2345678901234567e+20], "a": {"乙": null, "b": true}}'
    )
    ingest(engine, raw_object(SUPPLY_DEMAND, T0, document.encode()))
    header = "時間,備註,用電(萬瓩),區域,發電(萬瓩),AREA\r\n"
    lines = '20261220T090000,"a,b",40.0,東部,-,E\r\n20261220T090000,,1100.0,北部,1000.0,N\r\n'
    ingest(engine, raw_object(REGIONS, T0, f"\ufeff{header}{lines}".encode()))

    supply, regional = rebuilt(engine)

    assert gzip.decompress(supply.obj.body).decode() == (
        '{"a":{"b":true,"乙":null},"records":[{"curr_load":"3000.0","curr_util_rate":"80.5"}],'
        '"z":[10000000000000000,0.0,1.5,7,1.5e-07,123456789012345670000]}'
    )
    assert gzip.decompress(regional.obj.body).decode() == (
        "時間,區域,發電(萬瓩),用電(萬瓩),AREA,備註\r\n"
        "20261220T090000,北部,1000.0,1100.0,N,\r\n"
        '20261220T090000,東部,-,40.0,E,"a,b"\r\n'
    )


def rebuilding_twice_gives_the_same_objects(engine: Engine) -> None:
    ingest_history(engine)

    first, second = rebuilt(engine), rebuilt(engine)

    assert first == second
    assert {item.obj.metadata.source for item in first} == set(SOURCES)


def a_sound_history_passes_its_audit(engine: Engine) -> None:
    ingest_history(engine)

    audit = _audited(engine)

    assert audit.passed
    assert audit.object_counts == {
        "taipower_supply_demand": 2,
        "taipower_regional_supply_demand": 2,
        "taipower_unit_generation": 2,
        "cwa_observation": 2,
        "cwa_forecast_f_d0047_089": 2,
        "cwa_forecast_f_d0047_091": 1,
    }
    assert set(audit.counts.values()) == {0}


def each_kind_of_broken_row_is_found_and_nothing_else(engine: Engine) -> None:
    for name, broken in BROKEN_ROWS.items():
        empty_ingestion_tables(engine)
        ingest_history(engine)
        execute(engine, broken.statement)

        audit = _audited(engine)

        assert not audit.passed, name
        found = {check: count for check, count in audit.counts.items() if count}
        assert found == {(broken.source_id, broken.item): broken.count}, name
        assert audit.problems[0].row == broken.row, name


def _audited(engine: Engine) -> Audit:
    with reading(engine) as conn:
        return audit_rows(conn)


SCENARIOS: dict[str, Callable[[Engine], None]] = {
    scenario.__name__: scenario
    for scenario in (
        a_snapshot_keeps_its_slot_and_is_fetched_when_first_stored,
        importing_the_objects_gives_the_same_rows,
        the_history_has_every_way_rows_differ_from_their_response,
        units_are_fetched_when_the_first_unit_row_was_stored,
        cwa_objects_keep_the_original_fetch_time_in_their_metadata,
        rebuilt_bytes_are_fixed,
        rebuilding_twice_gives_the_same_objects,
        a_sound_history_passes_its_audit,
        each_kind_of_broken_row_is_found_and_nothing_else,
    )
}
