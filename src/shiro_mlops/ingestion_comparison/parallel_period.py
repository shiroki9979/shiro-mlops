"""Checks that the cloud fetched whatever the host ingested in a period, with the same values."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from operator import attrgetter
from typing import Any, NamedTuple

from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.read_only import read_only
from shiro_mlops.core.schema_migrations import ROW_FETCH_TIME_COLUMNS
from shiro_mlops.core.storage_time import half_open_window, to_storage_time
from shiro_mlops.ingestion_comparison.reading import (
    DEFAULT_KEYS_KEPT,
    EVERY_ROW,
    Condition,
    ListedKeys,
    Row,
    TableShape,
    aligned,
    encoded,
    read_in_key_order,
    require_same_migrations,
    table_shapes,
)
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS

_COVERED_BY = {
    "raw_taipower_supply_demand_snapshot": ("observed_at",),
    "raw_taipower_regional_supply_demand_snapshot": ("observed_at",),
    "raw_taipower_unit_generation_snapshot": ("observed_at",),
    "raw_cwa_station_observation": ("observed_at", "station_id"),
    "raw_cwa_forecast_release": ("dataset_id", "issued_at", "source_updated_at"),
}
"""What the cloud must have of each source: one item per distinct value of these columns."""

_SAME_SOURCE_TIME = {
    "raw_taipower_regional_supply_demand_snapshot": ("source_time", "region"),
    "raw_taipower_unit_generation_snapshot": ("source_time", "unit_type", "unit_name"),
    "raw_cwa_station_observation": ("observed_at", "station_id"),
    "raw_cwa_township_forecast": (
        "dataset_id",
        "issued_at",
        "source_updated_at",
        "valid_from",
        "valid_to",
        "geocode",
    ),
}
"""The columns that say two rows state the same source reading. The nationwide supply and demand
response has no usable source time, so only its coverage is checked."""


@dataclass(frozen=True)
class SourceCoverage:
    """One source's items first stored in the period: those of the baseline, those the candidate
    lacks, and how many the candidate alone has."""

    source_id: str
    checked: int
    missing: ListedKeys
    only_in_candidate: int

    @property
    def nothing_checked(self) -> bool:
        """The baseline first stored nothing of this source in the period."""
        return not self.checked


@dataclass(frozen=True)
class SourceTimeValues:
    """How many source readings of one table both sides hold, and those whose values differ."""

    table: str
    compared: int
    different: ListedKeys

    @property
    def nothing_compared(self) -> bool:
        return not self.compared


@dataclass(frozen=True)
class ParallelReport:
    """The whole check; what only the candidate has does not fail it.

    A period in which the baseline first stored nothing at all fails; one source without items
    does not.
    """

    coverage: tuple[SourceCoverage, ...]
    values: tuple[SourceTimeValues, ...]

    @property
    def passed(self) -> bool:
        missing = any(source.missing.count for source in self.coverage)
        different = any(table.different.count for table in self.values)
        return not (self.nothing_checked or missing or different)

    @property
    def nothing_checked(self) -> bool:
        return all(source.nothing_checked for source in self.coverage)


def check_parallel_period(
    baseline: Engine,
    candidate: Engine,
    start: datetime,
    end: datetime,
    *,
    keys_kept: int = DEFAULT_KEYS_KEPT,
) -> ParallelReport:
    """Check what the baseline first stored in the Taiwan-local ``[start, end)``.

    The host's own ingestion wrote the baseline; the candidate imported the cloud's objects only.

    Raises
    ------
    ValueError
        If the period does not end after it starts.
    SchemaMigrationMismatchError
        If the two databases record different schema migrations.
    """
    if to_storage_time(end) <= to_storage_time(start):
        raise ValueError(f"The period must end after it starts: {start} to {end}")
    with read_only(baseline) as of_baseline, read_only(candidate) as of_candidate:
        require_same_migrations(of_baseline, of_candidate)
        check = _ParallelCheck(
            of_baseline, of_candidate, to_storage_time(start), to_storage_time(end), keys_kept
        )
        return ParallelReport(
            coverage=tuple(
                check.coverage(source_id, table)
                for source_id in SOURCE_IMPORTS
                for table in _covered_tables(source_id)
            ),
            values=tuple(check.values(table) for table in _SAME_SOURCE_TIME),
        )


def _covered_tables(source_id: str) -> list[str]:
    """The source's tables that hold its items; without one it would go unchecked unnoticed."""
    declared = SOURCE_IMPORTS[source_id].tables
    covered = [table for table in declared if table in _COVERED_BY]
    if not covered:
        raise LookupError(
            f"The parallel check covers no table of source {source_id}: {', '.join(declared)}"
        )
    return covered


class _Readings(NamedTuple):
    """The distinct values one side holds under one source time."""

    key: tuple[Any, ...]
    values: dict[bytes, tuple[Any, ...]]


@dataclass(frozen=True)
class _ParallelCheck:
    baseline: Connection
    candidate: Connection
    start: datetime
    end: datetime
    keys_kept: int

    def coverage(self, source_id: str, table: str) -> SourceCoverage:
        columns = _COVERED_BY[table]
        of_baseline, of_candidate = table_shapes(self.baseline, self.candidate, table)
        checked, only_in_candidate, missing = 0, 0, ListedKeys(self.keys_kept)
        for left, right in aligned(
            _first_stored(self.baseline, of_baseline, source_id),
            _first_stored(self.candidate, of_candidate, source_id),
        ):
            if left is not None and self._in_period(left):
                checked += 1
                if right is None:
                    missing.add(columns, left.key)
            elif left is None and right is not None and self._in_period(right):
                only_in_candidate += 1
        return SourceCoverage(source_id, checked, missing, only_in_candidate)

    def _in_period(self, item: Row) -> bool:
        """An item without its time is in every period: nothing shows that it is outside."""
        [stored_at] = item.values
        return stored_at is None or self.start <= stored_at < self.end

    def values(self, table: str) -> SourceTimeValues:
        key = _SAME_SOURCE_TIME[table]
        of_baseline, of_candidate = table_shapes(self.baseline, self.candidate, table)
        columns = _reading_columns(of_baseline, key)
        compared, different = 0, ListedKeys(self.keys_kept)
        for left, right in aligned(
            _readings(self.baseline, of_baseline, key, self._stored_in_period()),
            _readings(self.candidate, of_candidate, key, EVERY_ROW),
        ):
            if left is None or right is None:
                continue
            compared += 1
            distinct = left.values | right.values
            if len(distinct) > 1:
                different.add(key, left.key, _differing(columns, distinct))
        return SourceTimeValues(table, compared, different)

    def _stored_in_period(self) -> Condition:
        window = half_open_window("created_at", self.start, self.end)
        return Condition(f"(({window.sql}) OR created_at IS NULL)", window.params)


def _first_stored(connection: Connection, shape: TableShape, source_id: str) -> Iterator[Row]:
    """Each item of the source with the time its first row was stored."""
    dataset_id = SOURCE_IMPORTS[source_id].dataset_id
    of_source = (
        EVERY_ROW
        if dataset_id is None
        else Condition("dataset_id = :dataset_id", {"dataset_id": dataset_id})
    )
    return read_in_key_order(
        connection,
        shape.name,
        key=[shape.columns[column] for column in _COVERED_BY[shape.name]],
        values=[shape.computed("created_at", "MIN(created_at)")],
        condition=of_source,
        one_row_per_key=True,
    )


def _reading_columns(shape: TableShape, key: tuple[str, ...]) -> list[str]:
    """What the source stated, without the slot and when or as what the row was stored."""
    about_storing = {"observed_at", "created_at", "raw_payload"}
    fetch_times = ROW_FETCH_TIME_COLUMNS[shape.name]
    return sorted(set(shape.columns) - {*key, *about_storing, *fetch_times})


def _readings(
    connection: Connection, shape: TableShape, key: tuple[str, ...], condition: Condition
) -> Iterator[_Readings]:
    rows = read_in_key_order(
        connection,
        shape.name,
        key=[shape.columns[column] for column in key],
        values=[shape.columns[column] for column in _reading_columns(shape, key)],
        condition=condition,
    )
    for source_key, same in groupby(rows, key=attrgetter("key")):
        yield _Readings(source_key, {encoded(row.values): row.values for row in same})


def _differing(columns: list[str], distinct: dict[bytes, tuple[Any, ...]]) -> list[str]:
    return [
        column
        for column, values in zip(columns, zip(*distinct.values(), strict=True), strict=True)
        if len({encoded((value,)) for value in values}) > 1
    ]
