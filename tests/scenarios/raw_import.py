"""Raw-response import scenarios (ADR-0021 §2.4), shared across database dialects.

Each scenario empties the ingestion tables first, so it runs on a database of its own. Expected
values are literals or the rows of a rebuild, so passing on both dialects means both agree.
"""

import gzip
import random
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.storage_time import from_storage_time
from shiro_mlops.data.taipower_supply_demand_repository import TaipowerSupplyDemandRepository
from shiro_mlops.data.taipower_unit_generation_repository import TaipowerUnitGenerationRepository
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_import.importer import (
    ImportReport,
    RebuildRefusedError,
    SourceReport,
    import_raw_responses,
)
from shiro_mlops.raw_import.ingestion_tables import (
    INGESTION_TABLES,
    RAW_TABLES_A_REBUILD_KEEPS,
    clear_ingestion_tables,
)
from shiro_mlops.raw_import.ledger import ImportLedger, ImportOutcome, LedgerEntry
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.object_sources import StoredObject
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    ImportErrorKind,
    ImportState,
    LastImport,
    SourceImportRecord,
    keep_last_import,
    read_import_records,
    read_last_import,
)
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    LOCATIONS,
    OBSERVATIONS,
    REGIONS,
    SOURCES,
    SUPPLY_DEMAND,
    T0,
    UNITS,
    FakeObjects,
    connection_lost_at_an_error,
    forecasts,
    objects_holding,
    observations,
    one_object_of_every_source,
    overlapping_objects,
    raw_object,
    refuse_rows,
    regions,
    supply_demand,
    units,
)
from tests.scenarios.fetch_time import INGESTION_TABLES as SOURCE_TABLES
from tests.scenarios.fetch_time import stored_rows

NOW = datetime(2026, 12, 21, 12, 0)
FETCHED = datetime(2026, 12, 20, 9, 0, 5)
SLOT = datetime(2026, 12, 20, 9, 0)


@dataclass
class Clock:
    """Taiwan-local now, one second later at every reading."""

    now: datetime = NOW

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now


@dataclass
class Ticks:
    """A monotonic clock that moves only when a test moves it."""

    seconds: float = 0.0

    def __call__(self) -> float:
        return self.seconds


@dataclass
class Database:
    """The database under test and the clock its imports share."""

    engine: Engine
    clock: Clock = field(default_factory=Clock)

    def run(self, objects: FakeObjects, **options: Any) -> ImportReport:
        options.setdefault("clock", self.clock)
        options.setdefault("sleep", _never)
        return import_raw_responses(self.engine, objects, locations=LOCATIONS, **options)

    def rows(self) -> dict[str, list[dict[str, Any]]]:
        """The eight source tables whole, and the ledger without its import times."""
        tables = {table: stored_rows(self.engine, table) for table in SOURCE_TABLES}
        tables["ledger"] = [
            {name: value for name, value in row.items() if name != "imported_at"}
            for row in sorted(
                stored_rows(self.engine, "raw_import_object"), key=lambda row: row["object_key"]
            )
        ]
        return tables

    def everything(self) -> dict[str, list[dict[str, Any]]]:
        return {table: stored_rows(self.engine, table) for table in INGESTION_TABLES}

    def ledger(self) -> dict[str, LedgerEntry]:
        return {
            entry.key: entry for entry in ImportLedger(self.engine).entries_imported_after(None)
        }

    def states(self) -> dict[str, ImportState | None]:
        return {
            source_id: record.status and record.status.state
            for source_id, record in read_import_records(self.engine).items()
        }


def _never(seconds: float) -> None:
    raise AssertionError(f"waited {seconds} seconds without a reason to")


def _empty(engine: Engine) -> Database:
    ensure_timescale_hypertables(engine)
    with engine.begin() as connection:
        clear_ingestion_tables(connection)
    return Database(engine)


def _report_of(report: ImportReport, source_id: str) -> SourceReport:
    return next(source for source in report.sources if source.source_id == source_id)


def _rebuilt(database: Database, objects: Sequence[RawResponseObject]) -> dict[str, Any]:
    assert database.run(objects_holding(objects), rebuild=True).all_verified
    return database.rows()


def any_order_and_any_batches_equal_a_rebuild(engine: Engine) -> None:
    database = _empty(engine)
    objects = overlapping_objects()
    expected = _rebuilt(database, objects)
    assert all(expected[table] for table in SOURCE_TABLES)

    for seed in range(8):
        order = random.Random(seed)
        shuffled = order.sample(objects, len(objects))
        _empty(engine)
        source = FakeObjects()
        while shuffled:
            batch = [shuffled.pop() for _ in range(min(order.randint(1, 5), len(shuffled)))]
            source.add(*batch)
            database.run(source, full_comparison=True, objects_per_transaction=order.randint(1, 4))
        assert database.rows() == expected, seed


def values_are_the_last_fetched_and_knowledge_times_the_first(engine: Engine) -> None:
    """Worked examples, so the comparison with a rebuild is not the only witness."""
    database = _empty(engine)
    second, third = FETCHED + timedelta(minutes=2), FETCHED + timedelta(minutes=4)

    database.run(objects_holding(overlapping_objects()))

    [first_slot, _] = stored_rows(engine, "raw_taipower_supply_demand_snapshot")
    assert (first_slot["observed_at"], first_slot["curr_load_wan_kw"]) == (SLOT, 3001.0)
    assert (first_slot["fetched_at"], first_slot["created_at"]) == (second, FETCHED)
    taipei = next(
        row
        for row in stored_rows(engine, "raw_cwa_station_observation")
        if row["station_id"] == "466920"
    )
    assert (taipei["temperature_c"], taipei["fetched_at"]) == (21.0, third)
    township = next(
        row
        for row in stored_rows(engine, "raw_cwa_township_forecast")
        if (row["dataset_id"], row["geocode"]) == ("F-D0047-089", "63000000")
    )
    assert (township["temperature_c"], township["fetched_at"]) == (None, third)
    assert township["created_at"] == FETCHED


def times_come_from_the_metadata(engine: Engine) -> None:
    database = _empty(engine)
    database.clock.now = datetime(2030, 1, 1)

    database.run(objects_holding(one_object_of_every_source()))

    for table in ("raw_cwa_observation_batch", "raw_cwa_forecast_release"):
        assert {row["fetched_at"] for row in stored_rows(engine, table)} == {FETCHED}, table
    for table in (
        "raw_taipower_supply_demand_snapshot",
        "raw_taipower_regional_supply_demand_snapshot",
        "raw_taipower_unit_generation_batch",
        "raw_taipower_unit_generation_snapshot",
    ):
        assert {row["observed_at"] for row in stored_rows(engine, table)} == {SLOT}, table
    for table in SOURCE_TABLES:
        assert {row["created_at"] for row in stored_rows(engine, table)} == {FETCHED}, table
    slots = {entry.source_id: entry.slot for entry in database.ledger().values()}
    assert slots == {
        SUPPLY_DEMAND: SLOT,
        REGIONS: SLOT,
        UNITS: SLOT,
        OBSERVATIONS: None,
        FORECAST_089: None,
        FORECAST_091: None,
    }


def the_slot_is_taken_as_stated_not_derived(engine: Engine) -> None:
    """A backfilled object can carry a slot its fetch time does not floor to."""
    database = _empty(engine)
    built = supply_demand(T0)
    stated = datetime(2026, 12, 20, 0, 30, tzinfo=UTC)
    source = FakeObjects()
    source.add(replace(built, metadata=replace(built.metadata, slot=stated)))

    database.run(source)

    [row] = stored_rows(engine, "raw_taipower_supply_demand_snapshot")
    assert (row["observed_at"], row["fetched_at"]) == (datetime(2026, 12, 20, 8, 30), FETCHED)


def whole_responses_are_not_stored_but_regional_rows_are(engine: Engine) -> None:
    database = _empty(engine)
    database.run(objects_holding(one_object_of_every_source()))

    for table in (
        "raw_cwa_observation_batch",
        "raw_cwa_forecast_release",
        "raw_taipower_supply_demand_snapshot",
        "raw_taipower_unit_generation_batch",
    ):
        with engine.connect() as connection:
            stored, empty = connection.execute(
                text(f"SELECT COUNT(*), SUM(CASE WHEN raw_payload IS NULL THEN 1 END) FROM {table}")
            ).one()
        assert stored == empty > 0, table
    supply_demand_row = TaipowerSupplyDemandRepository(engine, auto_init=False).fetch(SLOT)
    unit_batch = TaipowerUnitGenerationRepository(engine, auto_init=False).fetch(SLOT)
    assert supply_demand_row is not None and supply_demand_row.raw_payload is None
    assert unit_batch is not None and unit_batch.raw_payload is None
    region_rows = stored_rows(engine, "raw_taipower_regional_supply_demand_snapshot")
    assert ["1100.0" in row["raw_payload"] for row in region_rows].count(True) == 1


def a_late_object_beyond_the_look_back_needs_a_full_comparison(engine: Engine) -> None:
    database = _empty(engine)
    recent = supply_demand(T0 + timedelta(hours=30))
    source = objects_holding([recent])
    assert _report_of(database.run(source), SUPPLY_DEMAND).full_comparison
    late, within = supply_demand(T0), supply_demand(T0 + timedelta(hours=6))
    source.add(late, within)

    incremental = _report_of(database.run(source), SUPPLY_DEMAND)
    assert set(database.ledger()) == {recent.key, within.key}
    assert (incremental.newly_imported, incremental.full_comparison) == (1, False)
    assert incremental.status.state is ImportState.VERIFIED

    full = _report_of(database.run(source, full_comparison=True), SUPPLY_DEMAND)
    assert set(database.ledger()) == {recent.key, within.key, late.key}
    assert (full.newly_imported, full.full_comparison) == (1, True)
    assert full.status.last_full_comparison_at == full.status.last_verified_at


def the_look_back_is_a_parameter(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding([supply_demand(T0 + timedelta(hours=30))])
    database.run(source)
    exactly_at_the_start, before_it = supply_demand(T0), supply_demand(T0 - timedelta(seconds=1))
    source.add(exactly_at_the_start, before_it)

    database.run(source, look_back=timedelta(hours=30))

    assert exactly_at_the_start.key in database.ledger()
    assert before_it.key not in database.ledger()


class _Crash(BaseException):
    """The process dying: nothing in the import may catch it."""


def an_interrupted_import_goes_on_from_the_last_commit(engine: Engine) -> None:
    """Killed before each object in turn, then run again."""
    database = _empty(engine)
    objects = overlapping_objects()
    expected = _rebuilt(database, objects)
    for survivors in range(len(objects)):
        _empty(engine)
        source = objects_holding(objects)

        def crash(_: Any, source: FakeObjects = source, survivors: int = survivors) -> None:
            if len(source.reads) == survivors:
                raise _Crash

        source.before_read = crash
        with pytest.raises(_Crash):
            database.run(source, objects_per_transaction=1)
        assert len(database.ledger()) == survivors

        source.before_read = None
        database.run(source, objects_per_transaction=3)
        assert database.rows() == expected, survivors
        assert sorted(source.reads) == sorted(source.objects), survivors


def rows_and_their_ledger_rows_commit_together(engine: Engine) -> None:
    """The import time is read after the rows are written and before the transaction commits."""
    database = _empty(engine)
    objects = overlapping_objects()
    expected = _rebuilt(database, objects)
    _empty(engine)
    source = objects_holding(objects)

    def dies() -> datetime:
        raise _Crash

    with pytest.raises(_Crash):
        database.run(source, clock=dies)
    assert all(not rows for rows in database.everything().values())

    database.run(source)
    assert database.rows() == expected


def the_time_limit_keeps_what_was_committed(engine: Engine) -> None:
    database = _empty(engine)
    fetch_times = [T0 + timedelta(minutes=10 * step) for step in range(4)]
    source = objects_holding(
        [*(supply_demand(at) for at in fetch_times), observations(T0, {"466920": "20"})]
    )
    ticks = Ticks()

    def takes_ten_seconds(_: Any) -> None:
        ticks.seconds += 10

    source.before_read = takes_ten_seconds
    report = database.run(source, time_limit=timedelta(seconds=25), monotonic=ticks)

    stopped = _report_of(report, SUPPLY_DEMAND)
    assert report.stopped_by_time_limit and not report.all_verified
    assert (stopped.newly_imported, stopped.stopped_by_time_limit) == (3, True)
    assert stopped.coverage is not None
    assert stopped.coverage.first_fetched_at == FETCHED
    assert stopped.coverage.last_fetched_at == FETCHED + timedelta(minutes=20)
    assert stopped.coverage.first_slot == SLOT
    assert stopped.coverage.last_slot == SLOT + timedelta(minutes=20)
    assert len(stored_rows(engine, "raw_taipower_supply_demand_snapshot")) == 3
    assert set(database.states().values()) == {ImportState.INCONSISTENT}
    error = read_import_records(engine)[OBSERVATIONS].status.last_error
    assert error is not None and error.kind is ImportErrorKind.TIME_LIMIT

    database.run(source, full_comparison=True)
    assert set(database.states().values()) == {ImportState.VERIFIED}
    assert sorted(source.reads) == sorted(source.objects)


def a_second_import_does_nothing_while_the_first_holds_the_lock(engine: Engine) -> None:
    """The second one runs from inside the first, on a connection of its own."""
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    others: list[ImportReport] = []
    ticks = Ticks()
    waits: list[float] = []

    def waits_for(seconds: float) -> None:
        waits.append(seconds)
        ticks.seconds += seconds

    def second_import(_: Any) -> None:
        if others:
            return
        before = database.everything()
        others.append(
            database.run(
                objects_holding(overlapping_objects()),
                rebuild=True,
                time_limit=timedelta(seconds=2.5),
                monotonic=ticks,
                sleep=waits_for,
            )
        )
        assert database.everything() == before

    source.before_read = second_import
    assert database.run(source, objects_per_transaction=1).all_verified

    assert others == [ImportReport(lock_acquired=False, sources=())]
    assert not others[0].all_verified
    assert sum(waits) == 2.5
    assert set(database.ledger()) == set(source.objects)


def a_waiting_import_starts_when_the_lock_is_released(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    holder = import_lock(engine, Deadline.starting_now(None, Ticks()), _never)
    assert holder.__enter__() is not None
    waits: list[float] = []

    def release(seconds: float) -> None:
        waits.append(seconds)
        holder.__exit__(None, None, None)

    asked: list[int] = []

    def full_comparison(_: Mapping[str, SourceImportRecord]) -> bool:
        asked.append(len(waits))
        return True

    report = database.run(source, sleep=release, full_comparison=full_comparison)

    assert report.all_verified
    assert asked == [1], "the full comparison is decided once, after the lock is held"


def a_failed_import_releases_the_lock(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())

    def dies(_: Any) -> None:
        raise _Crash

    source.before_read = dies
    with pytest.raises(_Crash):
        database.run(source)
    source.before_read = None

    assert database.run(source, time_limit=timedelta(seconds=5), monotonic=Ticks()).all_verified


def the_full_comparison_is_decided_from_the_records(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    seen: list[Mapping[str, SourceImportRecord]] = []

    def only_the_first_time(records: Mapping[str, SourceImportRecord]) -> bool:
        seen.append(records)
        return any(record.status is None for record in records.values())

    database.run(source, full_comparison=only_the_first_time)
    second = database.run(source, full_comparison=only_the_first_time)

    assert [report.full_comparison for report in second.sources] == [False] * 6
    assert seen[1] == {
        source_id: replace(record, status=seen[1][source_id].status)
        for source_id, record in read_import_records(engine).items()
    }


_KEPT_ROWS = {
    "raw_import_last_outcome": (
        "INSERT INTO raw_import_last_outcome (id, outcome, ended_at, error) "
        "VALUES (1, 'failed', '2026-12-20 01:10:00+00:00', 'kept')"
    ),
    "raw_taipower_load": (
        "INSERT INTO raw_taipower_load (time, subject, load_mw, source, created_at) VALUES "
        "('2026-12-20 01:00:00+00:00', 'rebuild-check', 30000.0, 'kept', '2026-12-20 01:30:00+00:00')"
    ),
    "issued_forecast": (
        "INSERT INTO issued_forecast "
        "(task_id, issued_at, load_anchor, status, model_sha256, created_at) "
        "VALUES ('dynamic_horizon_forecast', '2026-12-20 01:10:00+00:00', "
        "'2026-12-20 00:00:00+00:00', 'normal', 'abc', '2026-12-20 01:10:00+00:00')"
    ),
    "worktree_update": (
        "INSERT INTO worktree_update (updated_at, from_commit, to_commit, outcome, forced, detail) "
        "VALUES ('2026-12-20 01:10:00+00:00', 'a', 'b', 'updated', FALSE, 'kept')"
    ),
}


def a_rebuild_empties_only_the_ingestion_tables(engine: Engine) -> None:
    database = _empty(engine)
    with engine.begin() as connection:
        for statement in _KEPT_ROWS.values():
            connection.exec_driver_sql(statement)
    kept = set(inspect(engine).get_table_names()) - set(INGESTION_TABLES)
    assert set(_KEPT_ROWS) | {"schema_migration"} <= kept
    before = {table: _all_rows(engine, table) for table in kept}
    assert all(before[table] for table in _KEPT_ROWS)
    database.run(objects_holding(overlapping_objects()))
    only = one_object_of_every_source()

    assert database.run(objects_holding(only), rebuild=True).all_verified

    assert set(database.ledger()) == {obj.key for obj in only}
    assert len(stored_rows(engine, "raw_taipower_supply_demand_snapshot")) == 1
    assert {table: _all_rows(engine, table) for table in kept} == before


def _all_rows(engine: Engine, table: str) -> list[str]:
    with engine.connect() as connection:
        return sorted(
            repr(tuple(row)) for row in connection.execute(text(f"SELECT * FROM {table}"))
        )


def without_the_rebuild_option_nothing_is_emptied(engine: Engine) -> None:
    database = _empty(engine)
    database.run(objects_holding(overlapping_objects()))
    before = database.rows()

    for options in ({}, {"full_comparison": True}, {"reparse": True}):
        database.run(FakeObjects(), **options)
        assert database.rows() == before, options


def a_rebuild_that_cannot_list_its_objects_empties_nothing(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    database.run(source)
    before = database.everything()

    source.failing_listings = {FORECAST_091}
    with pytest.raises(RebuildRefusedError, match="nothing was emptied"):
        database.run(source, rebuild=True)
    with pytest.raises(RebuildRefusedError, match="no object"):
        database.run(FakeObjects(), rebuild=True)

    assert database.everything() == before


def a_rebuild_that_would_lose_a_sources_rows_empties_nothing(engine: Engine) -> None:
    """Each source in turn has rows and no object; the forecast datasets share their tables."""
    database = _empty(engine)
    objects = one_object_of_every_source()
    database.run(objects_holding(objects))
    before = database.everything()

    for missing in SOURCES:
        others = objects_holding([obj for obj in objects if obj.metadata.source != missing])
        with pytest.raises(RebuildRefusedError, match="nothing was emptied") as refused:
            database.run(others, rebuild=True)
        assert [source for source in SOURCES if source in str(refused.value)] == [missing]
        assert database.everything() == before, missing


def a_source_with_neither_objects_nor_rows_does_not_block_a_rebuild(engine: Engine) -> None:
    database = _empty(engine)
    objects = [obj for obj in one_object_of_every_source() if obj.metadata.source != FORECAST_091]
    database.run(objects_holding(objects))

    assert database.run(objects_holding(objects), rebuild=True).all_verified


def every_source_names_the_tables_it_writes(engine: Engine) -> None:
    for source_id, declared in SOURCE_IMPORTS.items():
        database = _empty(engine)
        [only] = [obj for obj in one_object_of_every_source() if obj.metadata.source == source_id]
        database.run(objects_holding([only]))

        written = {table for table in SOURCE_TABLES if stored_rows(engine, table)}
        assert written == set(declared.tables), source_id


def an_interrupted_rebuild_is_finished_by_an_ordinary_import(engine: Engine) -> None:
    database = _empty(engine)
    objects = overlapping_objects()
    expected = _rebuilt(database, objects)
    source = objects_holding(objects)

    def dies_halfway(_: Any) -> None:
        if len(source.reads) == 7:
            raise _Crash

    source.before_read = dies_halfway
    with pytest.raises(_Crash):
        database.run(source, rebuild=True, objects_per_transaction=2)
    source.before_read = None
    database.run(source)

    assert database.rows() == expected


def an_unparseable_object_is_recorded_and_parsed_again_only_on_request(engine: Engine) -> None:
    database = _empty(engine)
    good = supply_demand(T0 + timedelta(minutes=10))
    broken = raw_object(SUPPLY_DEMAND, T0, b'{"records": "renamed"}')
    source = objects_holding([good, broken])

    first = _report_of(database.run(source), SUPPLY_DEMAND)
    entry = database.ledger()[broken.key]
    assert (first.newly_imported, first.unparseable) == (1, 1)
    assert first.status.state is ImportState.VERIFIED
    assert first.status.unparseable_count == 1
    assert entry.outcome is ImportOutcome.UNPARSEABLE
    assert "Payload missing records list" in (entry.unparseable_reason or "")
    assert (entry.fetched_at, entry.slot) == (FETCHED, SLOT)

    reads = len(source.reads)
    with _parser_fixed_to_read(SUPPLY_DEMAND, supply_demand(T0, 3100.0)):
        ordinary = _report_of(database.run(source, full_comparison=True), SUPPLY_DEMAND)
        assert (ordinary.newly_imported, len(source.reads)) == (0, reads)

        again = _report_of(database.run(source, reparse=True), SUPPLY_DEMAND)
    assert again.newly_imported == 1
    assert again.coverage is not None and again.coverage.first_fetched_at == FETCHED
    assert (again.status.state, again.status.unparseable_count) == (ImportState.VERIFIED, 0)
    assert database.ledger()[broken.key].outcome is ImportOutcome.IMPORTED
    assert database.ledger()[broken.key].unparseable_reason is None
    assert source.reads[reads:] == [broken.key]


@contextmanager
def _parser_fixed_to_read(source_id: str, readable: RawResponseObject) -> Iterator[None]:
    """The source's parser, corrected: it finds in any response the rows ``readable`` holds."""
    declared = SOURCE_IMPORTS[source_id]
    raw = gzip.decompress(readable.body)
    corrected = replace(
        declared, parse=lambda _, times, locations: declared.parse(raw, times, locations)
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(SOURCE_IMPORTS, source_id, corrected)
        yield


def an_object_still_unparseable_stays_recorded(engine: Engine) -> None:
    database = _empty(engine)
    broken = raw_object(OBSERVATIONS, T0, b"<html></html>")
    source = objects_holding([broken])
    database.run(source)

    report = _report_of(database.run(source, reparse=True), OBSERVATIONS)

    assert (report.newly_imported, report.unparseable) == (0, 1)
    assert report.status.unparseable_count == 1
    assert report.status.state is ImportState.VERIFIED


def objects_that_give_no_row_say_why(engine: Engine) -> None:
    """Everything wrong with an object's own content, one minute apart in one source."""
    database = _empty(engine)
    source = FakeObjects()
    at = [T0 + timedelta(minutes=step) for step in range(8)]
    good = observations(at[0], {"466920": "20.0"})
    metadata = good.metadata.to_mapping()

    def add(moment: datetime, reason: str, body: bytes, changes: dict[str, str | None]) -> str:
        built = observations(moment, {"466920": "20.0"})
        stored = {**built.metadata.to_mapping(), **changes}
        source.objects[built.key] = StoredObject(
            body or built.body, {k: v for k, v in stored.items() if v is not None}
        )
        expected[built.key] = reason
        return built.key

    expected: dict[str, str] = {}
    add(at[1], "cannot decompress", b"not gzip", {})
    add(at[2], "content SHA-256", b"", {"content-sha256": "0" * 64})
    without_metadata = add(at[3], "missing", b"", dict.fromkeys(metadata))
    add(at[4], "states a slot", b"", {"slot": "2026-12-20T01:00:00Z"})
    add(at[5], "not the key's", b"", {"fetched-at": "2026-12-19T00:00:00.000000Z"})
    add(at[6], "not the key's", b"", {"source": SUPPLY_DEMAND})
    nothing_configured = observations(at[7], {"999999": "20.0"})
    source.add(nothing_configured)
    expected[nothing_configured.key] = "no observation of any configured station"
    stray = f"source={OBSERVATIONS}/notes.txt"
    source.objects[stray] = StoredObject(b"", {})
    expected[stray] = "the key is not one this source writes"

    report = _report_of(database.run(source), OBSERVATIONS)

    ledger = database.ledger()
    assert set(ledger) == set(expected)
    for key, reason in expected.items():
        assert ledger[key].outcome is ImportOutcome.UNPARSEABLE, key
        assert reason in (ledger[key].unparseable_reason or ""), key
    assert ledger[without_metadata].fetched_at == FETCHED + timedelta(minutes=3)
    assert ledger[stray].fetched_at is None and stray not in source.reads
    assert (report.newly_imported, report.coverage) == (0, None)
    assert report.status.state is ImportState.VERIFIED
    assert stored_rows(engine, "raw_cwa_observation_batch") == []


def a_partly_complete_object_is_imported_with_warnings(engine: Engine) -> None:
    database = _empty(engine)
    missing_station = observations(T0, {"466920": "20.0"})
    missing_township = forecasts(T0, {"63000000": "20"})
    bad_region = regions(T0, {"北部": "1100.0", "中部": "broken"})
    bad_unit = units(T0, {"A": "10", "B": "broken"})

    report = database.run(
        objects_holding([missing_station, missing_township, bad_region, bad_unit])
    )

    ledger = database.ledger()
    assert ledger[missing_station.key].warnings == ("missing station 467490",)
    assert ledger[missing_township.key].warnings == ("missing township 66000000",)
    [region_warning] = ledger[bad_region.key].warnings
    assert "row 2" in region_warning and "broken" in region_warning
    [unit_warning] = ledger[bad_unit.key].warnings
    assert "row 2" in unit_warning and "B" in unit_warning and "broken" in unit_warning
    assert {entry.outcome for entry in ledger.values()} == {ImportOutcome.IMPORTED}
    assert report.all_verified
    assert sum(source.with_warnings for source in report.sources) == 4


def an_unreachable_source_leaves_the_others_verified(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    first = database.run(source)
    verified_at = _report_of(first, REGIONS).status.last_verified_at
    source.add(*one_object_of_every_source(T0 + timedelta(hours=1)))
    source.failing_listings = {REGIONS}
    source.failing_reads = {key for key in source.objects if FORECAST_089 in key}

    report = database.run(source)

    assert not report.all_verified
    records = read_import_records(engine)
    states = {source_id: record.status.state for source_id, record in records.items()}
    assert {key for key, state in states.items() if state is ImportState.UNREACHABLE} == {
        REGIONS,
        FORECAST_089,
    }
    regional = records[REGIONS].status
    assert regional.last_verified_at == verified_at
    assert regional.last_error.kind is ImportErrorKind.LISTING_FAILED
    assert regional.last_error.message == "ListObjectsV2 failed: EndpointConnectionError"
    assert records[FORECAST_089].status.last_error.kind is ImportErrorKind.READ_FAILED
    assert records[REGIONS].watermark == FETCHED
    assert records[SUPPLY_DEMAND].watermark == FETCHED + timedelta(hours=1)

    source.failing_listings, source.failing_reads = set(), set()
    assert database.run(source).all_verified
    assert read_import_records(engine)[REGIONS].status.last_error == regional.last_error


def _objects_around_a_bad_one() -> tuple[FakeObjects, list[RawResponseObject]]:
    """Every source, and in the nationwide one four objects of which the third is to fail."""
    added = [supply_demand(T0 + timedelta(minutes=10 * step)) for step in range(1, 5)]
    return objects_holding([*one_object_of_every_source(), *added]), added


def rows_the_database_refuses_stop_their_source_alone(engine: Engine) -> None:
    """The objects before the bad one are kept, in whatever batch they were read with it."""
    database = _empty(engine)
    source, [*before, bad, after] = _objects_around_a_bad_one()

    with pytest.MonkeyPatch.context() as patch:
        refuse_rows(patch, bad)
        report = database.run(source)

    ledger = database.ledger()
    assert set(source.objects) - set(ledger) == {bad.key, after.key}
    assert len(stored_rows(engine, "raw_taipower_supply_demand_snapshot")) == 1 + len(before)
    assert _report_of(report, SUPPLY_DEMAND).newly_imported == 1 + len(before)
    assert not report.all_verified
    assert database.states() == {
        **dict.fromkeys(SOURCES, ImportState.VERIFIED),
        SUPPLY_DEMAND: ImportState.INCONSISTENT,
    }
    error = read_import_records(engine)[SUPPLY_DEMAND].status.last_error
    assert error.kind is ImportErrorKind.WRITE_FAILED
    assert bad.key in error.message and "IntegrityError" in error.message
    assert "s3cr3t" not in error.message and "INSERT" not in error.message

    assert database.run(source, full_comparison=True).all_verified
    assert set(database.ledger()) == set(source.objects)


def an_object_the_mirror_cannot_keep_stops_its_source_alone(engine: Engine) -> None:
    database = _empty(engine)
    source, [*_, bad, after] = _objects_around_a_bad_one()
    source.unkeepable = {bad.key}

    database.run(source)

    assert set(source.objects) - set(database.ledger()) == {bad.key, after.key}
    assert database.states() == {
        **dict.fromkeys(SOURCES, ImportState.VERIFIED),
        SUPPLY_DEMAND: ImportState.INCONSISTENT,
    }
    error = read_import_records(engine)[SUPPLY_DEMAND].status.last_error
    assert error.kind is ImportErrorKind.WRITE_FAILED
    assert bad.key in error.message


def a_lost_connection_ends_the_import_with_nothing_more_written(engine: Engine) -> None:
    """The lock went with it; on a new connection the import would write without one."""
    database = _empty(engine)
    source, [*_, bad, _] = _objects_around_a_bad_one()

    with pytest.MonkeyPatch.context() as patch, connection_lost_at_an_error(engine):
        refuse_rows(patch, bad)
        with pytest.raises(IntegrityError):
            database.run(source)

    assert all(not rows for rows in database.everything().values())
    assert database.run(source).all_verified


def an_object_that_differs_from_the_ledger_is_inconsistent(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding([supply_demand(T0)])
    database.run(source)
    changed = supply_demand(T0, 9999.0)
    source.add(changed)

    report = database.run(source)

    status = _report_of(report, SUPPLY_DEMAND).status
    assert status.state is ImportState.INCONSISTENT
    assert status.last_error.kind is ImportErrorKind.OBJECT_CHANGED
    assert changed.key in status.last_error.message
    [row] = stored_rows(engine, "raw_taipower_supply_demand_snapshot")
    assert row["curr_load_wan_kw"] == 3000.0


def a_failed_full_comparison_stays_failed_until_one_passes(engine: Engine) -> None:
    database = _empty(engine)
    old, recent = supply_demand(T0), supply_demand(T0 + timedelta(hours=48))
    source = objects_holding([old, recent])
    database.run(source)
    original = source.objects[old.key]
    source.add(supply_demand(T0, 9999.0))
    failed = _report_of(database.run(source, full_comparison=True), SUPPLY_DEMAND).status
    assert (failed.state, failed.last_full_comparison_passed) == (ImportState.INCONSISTENT, False)

    source.objects[old.key] = original
    incremental = _report_of(database.run(source), SUPPLY_DEMAND).status
    assert incremental.state is ImportState.INCONSISTENT
    assert incremental.last_error.kind is ImportErrorKind.FULL_COMPARISON_NOT_PASSED

    full = _report_of(database.run(source, full_comparison=True), SUPPLY_DEMAND).status
    assert (full.state, full.last_full_comparison_passed) == (ImportState.VERIFIED, True)


def a_key_missing_from_the_listing_is_reported_without_changing_the_state(engine: Engine) -> None:
    database = _empty(engine)
    gone, there = supply_demand(T0), supply_demand(T0 + timedelta(minutes=10))
    source = objects_holding([gone, there])
    database.run(source)
    del source.objects[gone.key]

    assert _report_of(database.run(source), SUPPLY_DEMAND).unlisted_keys == ()
    full = _report_of(database.run(source, full_comparison=True), SUPPLY_DEMAND)

    assert full.unlisted_keys == (gone.key,)
    assert full.status.state is ImportState.VERIFIED


def an_offline_import_stores_rows_but_verifies_nothing(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    source.offline = True

    report = database.run(source, rebuild=True)

    assert not report.all_verified
    assert set(database.ledger()) == set(source.objects)
    for source_id, record in read_import_records(engine).items():
        assert record.status.state is ImportState.UNREACHABLE, source_id
        assert record.status.last_error.kind is ImportErrorKind.OFFLINE
        assert record.status.last_full_comparison_at is None


def a_fresh_database_has_no_record_of_any_source(engine: Engine) -> None:
    database = _empty(engine)
    assert read_import_records(engine) == {
        source_id: SourceImportRecord(source_id, None, None) for source_id in SOURCES
    }
    source = objects_holding(one_object_of_every_source())

    def dies_after_the_first_source(listed: Any) -> None:
        if SUPPLY_DEMAND not in listed.key:
            raise _Crash

    source.before_read = dies_after_the_first_source
    with pytest.raises(_Crash):
        database.run(source)

    assert database.states() == {
        **dict.fromkeys(SOURCES),
        SUPPLY_DEMAND: ImportState.VERIFIED,
    }


def the_ledger_answers_what_was_imported_after_a_moment(engine: Engine) -> None:
    database = _empty(engine)
    ledger = ImportLedger(engine)
    assert ledger.latest_import_time() is None
    broken = raw_object(REGIONS, T0 + timedelta(minutes=10), b"nothing")
    source = objects_holding([*one_object_of_every_source(), broken])
    database.run(source)
    first_ended = database.clock.now
    marker = ledger.latest_import_time()
    assert ledger.entries_imported_after(first_ended) == []
    later = one_object_of_every_source(T0 + timedelta(hours=1))
    source.add(*later)
    database.run(source)

    for moment in (first_ended, marker):
        found = ledger.entries_imported_after(moment)
        assert {entry.key for entry in found} == {obj.key for obj in later}
        [region] = ledger.entries_imported_after(moment, source_ids=[REGIONS])
        assert (region.source_id, region.outcome) == (REGIONS, ImportOutcome.IMPORTED)
        assert region.fetched_at == FETCHED + timedelta(hours=1)
        assert region.slot == SLOT + timedelta(hours=1)
    assert ledger.entries_imported_after(marker, source_ids=[]) == []

    second_ended = database.clock.now
    with _parser_fixed_to_read(REGIONS, regions(T0, {"北部": "1.0"})):
        database.run(source, reparse=True)
    [again] = ledger.entries_imported_after(second_ended)
    assert (again.key, again.outcome) == (broken.key, ImportOutcome.IMPORTED)


def import_times_increase_even_when_the_clock_does_not(engine: Engine) -> None:
    database = _empty(engine)
    ledger = ImportLedger(engine)
    source = objects_holding([supply_demand(T0)])
    database.run(source, clock=lambda: NOW)
    marker = ledger.latest_import_time()
    assert marker == NOW
    later = supply_demand(T0 + timedelta(minutes=10))
    source.add(later)

    database.run(source, clock=lambda: NOW - timedelta(days=1))

    assert [entry.key for entry in ledger.entries_imported_after(marker)] == [later.key]

    before_the_rebuild = ledger.latest_import_time()
    database.run(source, clock=lambda: NOW - timedelta(days=1), rebuild=True)
    assert len(ledger.entries_imported_after(before_the_rebuild)) == 2


def _commit_order(database: Database) -> list[str]:
    entries = ImportLedger(database.engine).entries_imported_after(None)
    return list(dict.fromkeys(entry.source_id for entry in entries))


def priority_sources_are_imported_first(engine: Engine) -> None:
    database = _empty(engine)
    objects = one_object_of_every_source()

    report = database.run(
        objects_holding(objects), priority=[FORECAST_091, OBSERVATIONS], rebuild=True
    )

    expected = [
        FORECAST_091,
        OBSERVATIONS,
        *(source_id for source_id in SOURCES if source_id not in {FORECAST_091, OBSERVATIONS}),
    ]
    assert _commit_order(database) == expected
    assert [source.source_id for source in report.sources] == expected

    _empty(engine)
    database.run(objects_holding(objects))
    assert _commit_order(database) == list(SOURCES)


def an_unknown_priority_source_changes_nothing(engine: Engine) -> None:
    database = _empty(engine)
    source = objects_holding(one_object_of_every_source())
    database.run(source)
    before = database.everything()

    with pytest.raises(ValueError, match="taipower_supply_demand"):
        database.run(source, priority=["nonsense"], rebuild=True)

    assert database.everything() == before


def objects_of_a_source_are_committed_in_fetch_order(engine: Engine) -> None:
    database = _empty(engine)
    fetch_times = [T0 + timedelta(minutes=step) for step in (5, 1, 3, 2, 4)]
    source = objects_holding([supply_demand(at) for at in fetch_times])

    database.run(source, objects_per_transaction=2)

    entries = ImportLedger(engine).entries_imported_after(None)
    assert [entry.fetched_at for entry in entries] == [
        from_storage_time(at, column="fetched_at") for at in sorted(fetch_times)
    ]
    assert len({entry.imported_at for entry in entries}) == 3


def every_raw_table_is_emptied_or_kept_on_purpose(engine: Engine) -> None:
    ensure_timescale_hypertables(engine)
    raw_tables = {name for name in inspect(engine).get_table_names() if name.startswith("raw_")}

    assert raw_tables == set(INGESTION_TABLES) | RAW_TABLES_A_REBUILD_KEEPS
    assert not set(INGESTION_TABLES) & RAW_TABLES_A_REBUILD_KEEPS


def the_last_import_is_replaced_and_reads_back_as_kept(engine: Engine) -> None:
    """Each end falls on one Taiwan day and another UTC day, so a lost offset would show."""
    ensure_timescale_hypertables(engine)
    assert read_last_import(engine) is None
    failed = LastImport(
        AttemptOutcome.FAILED, datetime(2026, 12, 21, 0, 5, 7, 123456), "OperationalError"
    )
    completed = LastImport(AttemptOutcome.COMPLETED, datetime(2026, 12, 22, 7, 59), None)

    for last in (failed, completed, failed):
        keep_last_import(engine, last)
        assert read_last_import(engine) == last

    assert len(stored_rows(engine, "raw_import_last_outcome")) == 1


def a_database_without_the_last_import_gains_it_and_keeps_its_rows(engine: Engine) -> None:
    database = _empty(engine)
    database.run(objects_holding(one_object_of_every_source()))
    before = database.everything()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE raw_import_last_outcome")

    ensure_timescale_hypertables(engine)

    assert read_last_import(engine) is None
    last = LastImport(AttemptOutcome.COMPLETED, NOW, None)
    keep_last_import(engine, last)
    assert read_last_import(engine) == last
    assert database.everything() == before


SCENARIOS: dict[str, Callable[[Engine], None]] = {
    scenario.__name__: scenario
    for scenario in (
        any_order_and_any_batches_equal_a_rebuild,
        values_are_the_last_fetched_and_knowledge_times_the_first,
        times_come_from_the_metadata,
        the_slot_is_taken_as_stated_not_derived,
        whole_responses_are_not_stored_but_regional_rows_are,
        a_late_object_beyond_the_look_back_needs_a_full_comparison,
        the_look_back_is_a_parameter,
        an_interrupted_import_goes_on_from_the_last_commit,
        rows_and_their_ledger_rows_commit_together,
        the_time_limit_keeps_what_was_committed,
        a_second_import_does_nothing_while_the_first_holds_the_lock,
        a_waiting_import_starts_when_the_lock_is_released,
        a_failed_import_releases_the_lock,
        the_full_comparison_is_decided_from_the_records,
        a_rebuild_empties_only_the_ingestion_tables,
        without_the_rebuild_option_nothing_is_emptied,
        a_rebuild_that_cannot_list_its_objects_empties_nothing,
        a_rebuild_that_would_lose_a_sources_rows_empties_nothing,
        a_source_with_neither_objects_nor_rows_does_not_block_a_rebuild,
        every_source_names_the_tables_it_writes,
        an_interrupted_rebuild_is_finished_by_an_ordinary_import,
        an_unparseable_object_is_recorded_and_parsed_again_only_on_request,
        an_object_still_unparseable_stays_recorded,
        objects_that_give_no_row_say_why,
        a_partly_complete_object_is_imported_with_warnings,
        an_unreachable_source_leaves_the_others_verified,
        rows_the_database_refuses_stop_their_source_alone,
        an_object_the_mirror_cannot_keep_stops_its_source_alone,
        a_lost_connection_ends_the_import_with_nothing_more_written,
        an_object_that_differs_from_the_ledger_is_inconsistent,
        a_failed_full_comparison_stays_failed_until_one_passes,
        a_key_missing_from_the_listing_is_reported_without_changing_the_state,
        an_offline_import_stores_rows_but_verifies_nothing,
        a_fresh_database_has_no_record_of_any_source,
        the_ledger_answers_what_was_imported_after_a_moment,
        import_times_increase_even_when_the_clock_does_not,
        priority_sources_are_imported_first,
        an_unknown_priority_source_changes_nothing,
        objects_of_a_source_are_committed_in_fetch_order,
        every_raw_table_is_emptied_or_kept_on_purpose,
        the_last_import_is_replaced_and_reads_back_as_kept,
        a_database_without_the_last_import_gains_it_and_keeps_its_rows,
    )
}
