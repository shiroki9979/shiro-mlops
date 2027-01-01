"""Comparisons of two databases' ingestion tables (ADR-0021), shared across database dialects.

Each scenario fills two empty databases. Expected values are literals, so passing on every pair
of dialects means all of them agree.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from shiro_mlops.core.read_only import read_only
from shiro_mlops.ingestion_comparison.parallel_period import check_parallel_period
from shiro_mlops.ingestion_comparison.reading import SchemaMigrationMismatchError
from shiro_mlops.ingestion_comparison.tables import (
    ComparisonMode,
    ExpectedDifference,
    Problem,
    TableComparison,
    TableReport,
    compare_ingestion_tables,
)
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    FORECAST_091,
    LOCATIONS,
    OBSERVATIONS,
    T0,
    forecasts,
    objects_holding,
    observations,
    one_object_of_every_source,
    raw_object,
    regions,
    supply_demand,
    units,
)

SUPPLY_DEMAND_KEY = "source=taipower_supply_demand/date=2026-12-20/20261220T010005.000000Z.json.gz"
OBSERVATIONS_KEY = "source=cwa_observation/date=2026-12-20/20261220T010005.000000Z.json.gz"
NEXT_SLOT = T0 + timedelta(minutes=10)
"""09:10:05 in Taiwan."""
REGIONS_TABLE = "raw_taipower_regional_supply_demand_snapshot"


@dataclass(frozen=True)
class Databases:
    """The two sides, migrated and empty."""

    baseline: Engine
    candidate: Engine


def _import(engine: Engine, objects: Sequence[RawResponseObject]) -> None:
    assert import_raw_responses(engine, objects_holding(objects), locations=LOCATIONS).all_verified


def _import_both(databases: Databases, objects: Sequence[RawResponseObject] | None = None) -> None:
    held = one_object_of_every_source() if objects is None else objects
    _import(databases.baseline, held)
    _import(databases.candidate, held)


def _change(engine: Engine, statement: str, **params: Any) -> None:
    with engine.begin() as connection:
        assert connection.execute(text(statement), params).rowcount > 0


def _table(report: TableReport, table: str) -> TableComparison:
    return next(compared for compared in report.tables if compared.table == table)


def _problems(report: TableReport) -> dict[tuple[str, Problem], list[str]]:
    """Every problem found, by table and kind."""
    return {
        (table.table, problem): list(listed.keys)
        for table in report.tables
        for problem, listed in table.problems.items()
        if listed.count
    }


def equal_imports_pass(databases: Databases) -> None:
    _import_both(databases)

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert report.passed
    assert _problems(report) == {}
    assert {table.table: table.baseline.rows for table in report.tables} == {
        "raw_cwa_observation_batch": 1,
        "raw_cwa_station_observation": 2,
        "raw_cwa_forecast_release": 2,
        "raw_cwa_township_forecast": 4,
        "raw_taipower_supply_demand_snapshot": 1,
        "raw_taipower_regional_supply_demand_snapshot": 2,
        "raw_taipower_unit_generation_batch": 1,
        "raw_taipower_unit_generation_snapshot": 2,
        "raw_import_object": 6,
    }
    assert all(table.baseline == table.candidate for table in report.tables)


def a_missing_and_an_extra_row_fail(databases: Databases) -> None:
    _import_both(databases)
    _change(databases.candidate, f"DELETE FROM {REGIONS_TABLE} WHERE region = '北部'")
    _change(
        databases.baseline,
        "DELETE FROM raw_taipower_unit_generation_snapshot WHERE unit_name = 'A'",
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert not report.passed
    assert _problems(report) == {
        (REGIONS_TABLE, Problem.ONLY_IN_BASELINE): [
            "observed_at=2026-12-20 09:00:00+08:00 region=北部"
        ],
        ("raw_taipower_unit_generation_snapshot", Problem.ONLY_IN_CANDIDATE): [
            "observed_at=2026-12-20 09:00:00+08:00 unit_type=燃氣 unit_name=A"
        ],
    }
    regions = _table(report, REGIONS_TABLE)
    assert (regions.baseline.rows, regions.candidate.rows) == (2, 1)
    assert regions.baseline.sha256 != regions.candidate.sha256


def text_keys_are_aligned_in_byte_order(databases: Databases) -> None:
    """These names mix case and signs, which a language's own order puts elsewhere."""
    names = {"B#1": "1", "a 2": "2", "A-10": "3", "_c": "4", "大潭CC#1": "5", "協和": "6"}
    _import_both(databases, [*one_object_of_every_source(), units(NEXT_SLOT, names)])
    _change(
        databases.candidate,
        "DELETE FROM raw_taipower_unit_generation_snapshot WHERE unit_name = 'a 2'",
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert _problems(report) == {
        ("raw_taipower_unit_generation_snapshot", Problem.ONLY_IN_BASELINE): [
            "observed_at=2026-12-20 09:10:00+08:00 unit_type=燃氣 unit_name=a 2"
        ]
    }


def a_differing_value_fails_naming_its_columns(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        f"UPDATE {REGIONS_TABLE} SET load_wan_kw = 901.5, generation_wan_kw = NULL "
        "WHERE region = '中部'",
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert not report.passed
    assert _problems(report) == {
        (REGIONS_TABLE, Problem.VALUES): [
            "observed_at=2026-12-20 09:00:00+08:00 region=中部 (generation_wan_kw, load_wan_kw)"
        ]
    }


def a_differing_knowledge_time_fails_apart_from_the_values(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        f"UPDATE {REGIONS_TABLE} SET created_at = :later WHERE region = '中部'",
        later=T0 + timedelta(microseconds=1),
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert not report.passed
    assert _problems(report) == {
        (REGIONS_TABLE, Problem.CREATED_AT): ["observed_at=2026-12-20 09:00:00+08:00 region=中部"]
    }


def json_is_compared_by_content_and_null_only_equals_null(databases: Databases) -> None:
    _import_both(databases)
    payload = f"UPDATE {REGIONS_TABLE} SET raw_payload = :payload"
    _change(databases.baseline, payload, payload='{"a": [1, 2.50], "b": "北"}')
    _change(databases.candidate, payload, payload='{"b":"\\u5317","a":[1.0,2.5]}')
    assert compare_ingestion_tables(databases.baseline, databases.candidate).passed

    _change(databases.candidate, payload, payload='{"b": "北", "a": [2.5, 1]}')
    _change(
        databases.candidate,
        "UPDATE raw_taipower_supply_demand_snapshot SET raw_payload = 'null'",
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert {(table, problem) for table, problem in _problems(report)} == {
        (REGIONS_TABLE, Problem.VALUES),
        ("raw_taipower_supply_demand_snapshot", Problem.VALUES),
    }


def a_ledger_that_lacks_a_key_or_has_another_outcome_fails(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        "DELETE FROM raw_import_object WHERE source_id = 'taipower_supply_demand'",
    )
    _change(
        databases.candidate,
        "UPDATE raw_import_object SET outcome = 'unparseable', unparseable_reason = 'empty' "
        "WHERE source_id = 'cwa_observation'",
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert not report.passed
    assert _problems(report) == {
        ("raw_import_object", Problem.ONLY_IN_BASELINE): [f"object_key={SUPPLY_DEMAND_KEY}"],
        ("raw_import_object", Problem.VALUES): [
            f"object_key={OBSERVATIONS_KEY} (outcome, unparseable_reason)"
        ],
    }


def every_key_is_counted_and_only_the_first_are_listed(databases: Databases) -> None:
    _import_both(databases)
    _change(databases.candidate, "DELETE FROM raw_cwa_township_forecast")

    report = compare_ingestion_tables(databases.baseline, databases.candidate, keys_kept=1)

    [listed] = [
        listed
        for listed in _table(report, "raw_cwa_township_forecast").problems.values()
        if listed.count
    ]
    assert listed.count == 4
    assert len(listed.keys) == 1


def rows_from_the_given_instant_on_are_not_compared(databases: Databases) -> None:
    _import(databases.baseline, one_object_of_every_source())
    _import(
        databases.candidate,
        [*one_object_of_every_source(), supply_demand(NEXT_SLOT), units(NEXT_SLOT, {"A": "11"})],
    )
    assert not compare_ingestion_tables(databases.baseline, databases.candidate).passed

    report = compare_ingestion_tables(databases.baseline, databases.candidate, before=NEXT_SLOT)

    assert _problems(report) == {}
    assert report.passed
    assert _table(report, "raw_import_object").candidate.rows == 6
    later = NEXT_SLOT + timedelta(microseconds=1)
    assert not compare_ingestion_tables(
        databases.baseline, databases.candidate, before=later
    ).passed


def a_row_in_range_on_one_side_only_is_missing_from_the_other(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        f"UPDATE {REGIONS_TABLE} SET created_at = :later WHERE region = '北部'",
        later=NEXT_SLOT,
    )
    _change(
        databases.baseline,
        f"UPDATE {REGIONS_TABLE} SET created_at = :later WHERE region = '中部'",
        later=NEXT_SLOT,
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate, before=NEXT_SLOT)

    assert _problems(report) == {
        (REGIONS_TABLE, Problem.ONLY_IN_BASELINE): [
            "observed_at=2026-12-20 09:00:00+08:00 region=北部"
        ],
        (REGIONS_TABLE, Problem.ONLY_IN_CANDIDATE): [
            "observed_at=2026-12-20 09:00:00+08:00 region=中部"
        ],
    }


def the_ledger_inside_the_range_still_has_to_match(databases: Databases) -> None:
    _import(databases.baseline, one_object_of_every_source())
    _import(databases.candidate, [*one_object_of_every_source(), supply_demand(NEXT_SLOT)])
    _change(
        databases.candidate,
        "DELETE FROM raw_import_object WHERE source_id = 'cwa_observation'",
    )
    _change(
        databases.candidate,
        "UPDATE raw_import_object SET outcome = 'unparseable', unparseable_reason = 'empty' "
        "WHERE source_id = 'taipower_supply_demand' AND fetched_at < :next_slot",
        next_slot=NEXT_SLOT,
    )

    report = compare_ingestion_tables(databases.baseline, databases.candidate, before=NEXT_SLOT)

    assert _problems(report) == {
        ("raw_import_object", Problem.ONLY_IN_BASELINE): [f"object_key={OBSERVATIONS_KEY}"],
        ("raw_import_object", Problem.VALUES): [
            f"object_key={SUPPLY_DEMAND_KEY} (outcome, unparseable_reason)"
        ],
    }


def a_row_without_its_time_is_in_every_range(databases: Databases) -> None:
    """Nothing shows that it came later, so leaving it out would hide it."""
    _import_both(databases)
    _change(databases.candidate, "DELETE FROM raw_import_object WHERE slot IS NULL")
    _change(databases.baseline, "UPDATE raw_import_object SET fetched_at = NULL")
    _change(databases.baseline, f"UPDATE {REGIONS_TABLE} SET created_at = NULL")

    report = compare_ingestion_tables(databases.baseline, databases.candidate, before=T0)

    assert {
        (table.table, problem): listed.count
        for table in report.tables
        for problem, listed in table.problems.items()
        if listed.count
    } == {
        (REGIONS_TABLE, Problem.ONLY_IN_BASELINE): 2,
        ("raw_import_object", Problem.ONLY_IN_BASELINE): 6,
    }


def comparing_no_row_at_all_fails(databases: Databases) -> None:
    """A wrong range or an empty database on both sides would otherwise look like a pass."""
    for mode in ComparisonMode:
        empty = compare_ingestion_tables(databases.baseline, databases.candidate, mode=mode)
        assert (empty.passed, empty.nothing_compared, _problems(empty)) == (False, True, {})

    _import_both(databases)
    for mode in ComparisonMode:
        out_of_range = compare_ingestion_tables(
            databases.baseline, databases.candidate, mode=mode, before=T0
        )
        assert (out_of_range.passed, out_of_range.nothing_compared) == (False, True)


def a_ledger_alone_is_no_comparison_of_the_data(databases: Databases) -> None:
    """Objects nothing could be read from leave a ledger row each and no data."""
    _import_both(databases, [raw_object(OBSERVATIONS, T0, b"<html>maintenance</html>")])

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert _table(report, "raw_import_object").baseline.rows == 1
    assert (report.passed, report.nothing_compared) == (False, True)


def one_table_without_rows_passes_and_is_marked(databases: Databases) -> None:
    _import_both(databases, [supply_demand(T0)])

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert report.passed
    assert not _table(report, "raw_taipower_supply_demand_snapshot").nothing_compared
    assert _table(report, REGIONS_TABLE).nothing_compared


UNIT_BATCHES = "raw_taipower_unit_generation_batch"
OBSERVATION_BATCHES = "raw_cwa_observation_batch"
RELEASES = "raw_cwa_forecast_release"
MIGRATED_AT = T0 + timedelta(days=5)


def _converted(report: TableReport) -> dict[tuple[str, ExpectedDifference], int]:
    """The rows each conversion affected, without the conversions that affected none."""
    return {
        (table.table, difference): rows
        for table in report.tables
        for difference, rows in table.conversions.items()
        if rows
    }


def _only_expected_in_cutover(
    databases: Databases,
    converted: dict[tuple[str, ExpectedDifference], int],
    strict_problems: set[tuple[str, Problem]],
) -> None:
    """Cutover mode passes and counts the difference; strict mode fails on the same one."""
    cutover = compare_ingestion_tables(
        databases.baseline, databases.candidate, mode=ComparisonMode.CUTOVER
    )
    assert _problems(cutover) == {}
    assert cutover.passed
    assert _converted(cutover) == converted
    assert all(table.baseline == table.candidate for table in cutover.tables)

    strict = compare_ingestion_tables(databases.baseline, databases.candidate)
    assert not strict.passed
    assert set(_problems(strict)) == strict_problems


def a_unit_header_takes_the_earliest_time_of_its_units(databases: Databases) -> None:
    """Migration 0006 stamped the headers it made with the time it ran."""
    _import_both(databases, [*one_object_of_every_source(), units(NEXT_SLOT, {"A": "11"})])
    _change(
        databases.baseline,
        f"UPDATE {UNIT_BATCHES} SET created_at = :migrated WHERE created_at < :next_slot",
        migrated=MIGRATED_AT,
        next_slot=NEXT_SLOT,
    )

    _only_expected_in_cutover(
        databases,
        {(UNIT_BATCHES, ExpectedDifference.UNIT_BATCH_CREATED_AT): 1},
        {(UNIT_BATCHES, Problem.CREATED_AT)},
    )


def an_observation_batch_is_found_by_its_knowledge_time(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.baseline,
        f"UPDATE {OBSERVATION_BATCHES} SET fetched_at = :started",
        started=T0 - timedelta(seconds=3),
    )

    _only_expected_in_cutover(
        databases,
        {(OBSERVATION_BATCHES, ExpectedDifference.OBSERVATION_BATCH_KEY): 1},
        {
            (OBSERVATION_BATCHES, Problem.ONLY_IN_BASELINE),
            (OBSERVATION_BATCHES, Problem.ONLY_IN_CANDIDATE),
        },
    )


def the_last_fetch_of_a_release_is_not_compared(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.baseline,
        f"UPDATE {RELEASES} SET fetched_at = :later WHERE dataset_id = 'F-D0047-089'",
        later=T0 + timedelta(hours=1),
    )

    _only_expected_in_cutover(
        databases,
        {(RELEASES, ExpectedDifference.RELEASE_FETCHED_AT): 1},
        {(RELEASES, Problem.VALUES)},
    )


def whole_responses_are_not_compared(databases: Databases) -> None:
    _import_both(databases)
    rows = {
        OBSERVATION_BATCHES: 1,
        RELEASES: 2,
        "raw_taipower_supply_demand_snapshot": 1,
        UNIT_BATCHES: 1,
    }
    for table in rows:
        _change(databases.baseline, f"UPDATE {table} SET raw_payload = '{{}}'")

    _only_expected_in_cutover(
        databases,
        {(table, ExpectedDifference.WHOLE_RESPONSE): count for table, count in rows.items()},
        {(table, Problem.VALUES) for table in rows},
    )


def row_fetch_times_are_not_compared(databases: Databases) -> None:
    _import_both(databases)
    rows = {
        "raw_cwa_station_observation": 2,
        "raw_cwa_township_forecast": 4,
        "raw_taipower_supply_demand_snapshot": 1,
        REGIONS_TABLE: 2,
        UNIT_BATCHES: 1,
        "raw_taipower_unit_generation_snapshot": 2,
    }
    for table in rows:
        _change(databases.baseline, f"UPDATE {table} SET fetched_at = NULL")
    _change(
        databases.baseline,
        "UPDATE raw_cwa_station_observation SET temperature_c_fetched_at = NULL, "
        "relative_humidity_pct_fetched_at = NULL",
    )

    _only_expected_in_cutover(
        databases,
        {(table, ExpectedDifference.ROW_FETCH_TIME): count for table, count in rows.items()},
        {(table, Problem.VALUES) for table in rows},
    )


def _cutover_problems(
    databases: Databases, before: datetime | None = None
) -> dict[tuple[str, Problem], list[str]]:
    report = compare_ingestion_tables(
        databases.baseline, databases.candidate, mode=ComparisonMode.CUTOVER, before=before
    )
    assert report.passed is not bool(_problems(report))
    return _problems(report)


def a_rebuilt_unit_header_off_its_units_earliest_time_fails(databases: Databases) -> None:
    """Even where it equals what the baseline stores."""
    _import_both(databases)
    for engine in (databases.baseline, databases.candidate):
        _change(engine, f"UPDATE {UNIT_BATCHES} SET created_at = :at", at=MIGRATED_AT)

    assert _cutover_problems(databases) == {
        (UNIT_BATCHES, Problem.CREATED_AT): ["observed_at=2026-12-20 09:00:00+08:00"]
    }


def other_differences_still_fail_in_cutover_mode(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        f"UPDATE {REGIONS_TABLE} SET raw_payload = '{{}}' WHERE region = '北部'",
    )
    _change(databases.candidate, f"UPDATE {RELEASES} SET missing_geocodes = '[\"1\"]'")
    _change(databases.candidate, f"DELETE FROM {OBSERVATION_BATCHES}")

    problems = _cutover_problems(databases)

    assert set(problems) == {
        (REGIONS_TABLE, Problem.VALUES),
        (RELEASES, Problem.VALUES),
        (OBSERVATION_BATCHES, Problem.ONLY_IN_BASELINE),
    }
    assert problems[REGIONS_TABLE, Problem.VALUES] == [
        "observed_at=2026-12-20 09:00:00+08:00 region=北部 (raw_payload)"
    ]


def cutover_mode_leaves_out_the_ledger(databases: Databases) -> None:
    """The host's own ingestion keeps none."""
    _import_both(databases)
    _change(databases.baseline, "DELETE FROM raw_import_object")

    assert _cutover_problems(databases) == {}


def a_unit_headers_range_follows_its_converted_time(databases: Databases) -> None:
    _import_both(databases)
    _change(databases.baseline, f"UPDATE {UNIT_BATCHES} SET created_at = :at", at=MIGRATED_AT)

    assert _cutover_problems(databases, before=NEXT_SLOT) == {}

    _change(databases.candidate, f"DELETE FROM {UNIT_BATCHES}")
    assert set(_cutover_problems(databases, before=NEXT_SLOT)) == {
        (UNIT_BATCHES, Problem.ONLY_IN_BASELINE)
    }


def databases_with_other_migrations_are_refused(databases: Databases) -> None:
    _import_both(databases)
    _change(
        databases.candidate,
        "DELETE FROM schema_migration WHERE id = '0015_add_issued_forecast_import_state'",
    )
    period = (T0, NEXT_SLOT)

    for refused in (
        lambda: compare_ingestion_tables(databases.baseline, databases.candidate),
        lambda: check_parallel_period(databases.baseline, databases.candidate, *period),
    ):
        with pytest.raises(
            SchemaMigrationMismatchError,
            match=r"only the baseline: \['0015_add_issued_forecast_import_state'\]; "
            r"only the candidate: \[\]",
        ):
            refused()


def neither_check_changes_a_database(databases: Databases) -> None:
    _import_both(databases)
    _change(databases.candidate, f"DELETE FROM {REGIONS_TABLE} WHERE region = '北部'")
    before = [_everything(databases.baseline), _everything(databases.candidate)]

    for mode in ComparisonMode:
        compare_ingestion_tables(databases.baseline, databases.candidate, mode=mode)
    check_parallel_period(databases.baseline, databases.candidate, T0, NEXT_SLOT)

    assert [_everything(databases.baseline), _everything(databases.candidate)] == before


def _everything(engine: Engine) -> dict[str, list[str]]:
    with engine.connect() as connection:
        return {
            table: sorted(str(row) for row in connection.execute(text(f"SELECT * FROM {table}")))
            for table in inspect(connection).get_table_names()
        }


def the_databases_are_read_on_connections_that_refuse_writes(databases: Databases) -> None:
    _import_both(databases)

    with (
        pytest.raises(DBAPIError, match="read-?only"),
        read_only(databases.baseline) as connection,
    ):
        connection.execute(text(f"DELETE FROM {REGIONS_TABLE}"))

    _change(databases.baseline, f"DELETE FROM {REGIONS_TABLE}")


def the_cloud_holding_everything_passes(databases: Databases) -> None:
    _import_both(databases)

    report = check_parallel_period(databases.baseline, databases.candidate, T0, NEXT_SLOT)

    assert report.passed
    assert {source.source_id: source.checked for source in report.coverage} == {
        "taipower_supply_demand": 1,
        "taipower_regional_supply_demand": 1,
        "taipower_unit_generation": 1,
        "cwa_observation": 2,
        "cwa_forecast_f_d0047_089": 1,
        "cwa_forecast_f_d0047_091": 1,
    }
    assert {table.table: table.compared for table in report.values} == {
        REGIONS_TABLE: 2,
        "raw_taipower_unit_generation_snapshot": 2,
        "raw_cwa_station_observation": 2,
        "raw_cwa_township_forecast": 4,
    }


def what_the_cloud_lacks_is_listed_by_source(databases: Databases) -> None:
    _import(databases.baseline, one_object_of_every_source())
    _import(
        databases.candidate,
        [
            observations(T0, {"466920": "20.0"}),
            forecasts(T0, {"63000000": "18", "66000000": "19"}, source_id=FORECAST_091),
        ],
    )

    report = check_parallel_period(databases.baseline, databases.candidate, T0, NEXT_SLOT)

    assert not report.passed
    slot = ["observed_at=2026-12-20 09:00:00+08:00"]
    assert {source.source_id: source.missing.keys for source in report.coverage} == {
        "taipower_supply_demand": slot,
        "taipower_regional_supply_demand": slot,
        "taipower_unit_generation": slot,
        "cwa_observation": ["observed_at=2026-12-20 09:00:00+08:00 station_id=467490"],
        "cwa_forecast_f_d0047_089": [
            "dataset_id=F-D0047-089 issued_at=2026-12-20 05:00:00+08:00 "
            "source_updated_at=2026-12-20 05:00:00+08:00"
        ],
        "cwa_forecast_f_d0047_091": [],
    }
    assert all(table.different.count == 0 for table in report.values)


def _different(databases: Databases) -> dict[str, list[str]]:
    report = check_parallel_period(databases.baseline, databases.candidate, T0, NEXT_SLOT)
    different = {table.table: table.different.keys for table in report.values}
    assert report.passed is not any(different.values())
    return {table: keys for table, keys in different.items() if keys}


def other_values_at_the_same_source_time_fail(databases: Databases) -> None:
    _import_both(databases)
    for statement in (
        f"UPDATE {REGIONS_TABLE} SET load_wan_kw = 1.5 WHERE region = '北部'",
        "UPDATE raw_taipower_unit_generation_snapshot SET remark = '歲修' WHERE unit_name = 'A'",
        "UPDATE raw_cwa_station_observation SET temperature_c = NULL WHERE station_id = '466920'",
        "UPDATE raw_cwa_township_forecast SET temperature_c = 30 "
        "WHERE geocode = '63000000' AND dataset_id = 'F-D0047-089'",
    ):
        _change(databases.candidate, statement)

    version = (
        "dataset_id=F-D0047-089 issued_at=2026-12-20 05:00:00+08:00 "
        "source_updated_at=2026-12-20 05:00:00+08:00"
    )
    assert _different(databases) == {
        REGIONS_TABLE: ["source_time=2026-12-20 09:00:00+08:00 region=北部 (load_wan_kw)"],
        "raw_taipower_unit_generation_snapshot": [
            "source_time=2026-12-20 09:00:00+08:00 unit_type=燃氣 unit_name=A (remark)"
        ],
        "raw_cwa_station_observation": [
            "observed_at=2026-12-20 09:00:00+08:00 station_id=466920 (temperature_c)"
        ],
        "raw_cwa_township_forecast": [
            f"{version} valid_from=2026-12-20 12:00:00+08:00 "
            "valid_to=2026-12-20 12:00:00+08:00 geocode=63000000 (temperature_c)"
        ],
    }


def regional_values_are_matched_by_source_time_not_by_slot(databases: Databases) -> None:
    """The cloud fetched in the next slot what the host fetched in this one."""
    other_slot = T0 + timedelta(minutes=10)
    _import(databases.baseline, [regions(T0, {"北部": "1100.0"})])
    _import(
        databases.candidate,
        [regions(T0, {"北部": "7.0"}, measured=T0 - timedelta(minutes=10))],
    )
    assert _different(databases) == {}

    _import(
        databases.candidate,
        [regions(other_slot, {"北部": "1101.0"}, measured=T0)],
    )
    assert _different(databases) == {
        REGIONS_TABLE: ["source_time=2026-12-20 09:00:00+08:00 region=北部 (load_wan_kw)"]
    }


def what_has_no_source_time_or_is_only_provenance_is_not_compared(databases: Databases) -> None:
    _import_both(databases)
    later = T0 + timedelta(seconds=30)
    _change(
        databases.candidate,
        "UPDATE raw_taipower_supply_demand_snapshot SET curr_load_wan_kw = 1, fetched_at = NULL",
    )
    _change(
        databases.candidate,
        f"UPDATE {REGIONS_TABLE} SET raw_payload = '{{}}', created_at = :later, fetched_at = NULL",
        later=later,
    )
    _change(
        databases.candidate,
        "UPDATE raw_cwa_station_observation SET created_at = :later, "
        "temperature_c_fetched_at = NULL",
        later=later,
    )

    assert _different(databases) == {}


def what_only_the_cloud_has_is_counted_and_passes(databases: Databases) -> None:
    _import(databases.baseline, one_object_of_every_source())
    later = T0 + timedelta(minutes=10)
    _import(
        databases.candidate,
        [
            *one_object_of_every_source(),
            supply_demand(later),
            supply_demand(T0 + timedelta(minutes=20)),
            units(later, {"A": "11"}),
        ],
    )

    report = check_parallel_period(
        databases.baseline, databases.candidate, T0, T0 + timedelta(minutes=20)
    )

    assert report.passed
    assert {
        source.source_id: source.only_in_candidate
        for source in report.coverage
        if source.only_in_candidate
    } == {"taipower_supply_demand": 1, "taipower_unit_generation": 1}


def only_what_was_first_stored_in_the_period_is_checked(databases: Databases) -> None:
    """The start is part of the period and the end is not."""
    _import(databases.baseline, [*one_object_of_every_source(), supply_demand(NEXT_SLOT)])
    _import(databases.candidate, [])
    a_moment = timedelta(microseconds=1)

    def missing(start: datetime, end: datetime) -> int:
        report = check_parallel_period(databases.baseline, databases.candidate, start, end)
        assert not report.passed
        assert report.nothing_checked is (end == NEXT_SLOT and start > T0)
        return sum(source.missing.count for source in report.coverage)

    assert missing(T0, NEXT_SLOT) == 7
    assert missing(T0 + a_moment, NEXT_SLOT) == 0
    assert missing(T0 + a_moment, NEXT_SLOT + a_moment) == 1


def a_slot_counts_from_the_first_of_its_rows(databases: Databases) -> None:
    """A region that joined the slot inside the period does not bring the slot into it."""
    in_the_period = supply_demand(T0 + timedelta(minutes=2))
    _import(databases.baseline, [regions(T0, {"北部": "1100.0", "中部": "900.0"}), in_the_period])
    _import(databases.candidate, [in_the_period])
    _change(
        databases.baseline,
        f"UPDATE {REGIONS_TABLE} SET created_at = :later WHERE region = '中部'",
        later=T0 + timedelta(minutes=1),
    )

    after_the_first = T0 + timedelta(seconds=1)
    report = check_parallel_period(
        databases.baseline, databases.candidate, after_the_first, NEXT_SLOT
    )

    assert report.passed
    assert {source.source_id for source in report.coverage if not source.nothing_checked} == {
        "taipower_supply_demand"
    }


def a_period_in_which_nothing_was_stored_fails(databases: Databases) -> None:
    """A wrong period or an empty baseline would otherwise look like a pass."""
    _import_both(databases)

    report = check_parallel_period(
        databases.baseline, databases.candidate, NEXT_SLOT, NEXT_SLOT + timedelta(days=7)
    )

    assert (report.passed, report.nothing_checked) == (False, True)
    assert all(source.missing.count == 0 for source in report.coverage)
    assert all(table.nothing_compared for table in report.values)


SCENARIOS: dict[str, Callable[[Databases], None]] = {
    scenario.__name__: scenario
    for scenario in (
        equal_imports_pass,
        a_missing_and_an_extra_row_fail,
        text_keys_are_aligned_in_byte_order,
        a_differing_value_fails_naming_its_columns,
        a_differing_knowledge_time_fails_apart_from_the_values,
        json_is_compared_by_content_and_null_only_equals_null,
        a_ledger_that_lacks_a_key_or_has_another_outcome_fails,
        every_key_is_counted_and_only_the_first_are_listed,
        rows_from_the_given_instant_on_are_not_compared,
        a_row_in_range_on_one_side_only_is_missing_from_the_other,
        the_ledger_inside_the_range_still_has_to_match,
        a_row_without_its_time_is_in_every_range,
        comparing_no_row_at_all_fails,
        a_ledger_alone_is_no_comparison_of_the_data,
        one_table_without_rows_passes_and_is_marked,
        a_unit_header_takes_the_earliest_time_of_its_units,
        an_observation_batch_is_found_by_its_knowledge_time,
        the_last_fetch_of_a_release_is_not_compared,
        whole_responses_are_not_compared,
        row_fetch_times_are_not_compared,
        a_rebuilt_unit_header_off_its_units_earliest_time_fails,
        other_differences_still_fail_in_cutover_mode,
        cutover_mode_leaves_out_the_ledger,
        a_unit_headers_range_follows_its_converted_time,
        databases_with_other_migrations_are_refused,
        neither_check_changes_a_database,
        the_databases_are_read_on_connections_that_refuse_writes,
        the_cloud_holding_everything_passes,
        what_the_cloud_lacks_is_listed_by_source,
        other_values_at_the_same_source_time_fail,
        regional_values_are_matched_by_source_time_not_by_slot,
        what_has_no_source_time_or_is_only_provenance_is_not_compared,
        what_only_the_cloud_has_is_counted_and_passes,
        only_what_was_first_stored_in_the_period_is_checked,
        a_slot_counts_from_the_first_of_its_rows,
        a_period_in_which_nothing_was_stored_fails,
    )
}
