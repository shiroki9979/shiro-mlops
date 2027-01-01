"""Compares the ingestion tables of two databases row by row."""

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import islice
from typing import Any, NamedTuple

from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.database import CWA_FORECAST_RELEASE_TABLE, CWA_OBSERVATION_BATCH_TABLE
from shiro_mlops.core.read_only import read_only
from shiro_mlops.core.schema_migrations import ROW_FETCH_TIME_COLUMNS, WHOLE_RESPONSE_TABLES
from shiro_mlops.core.storage_time import window_before
from shiro_mlops.ingestion_comparison.reading import (
    DEFAULT_KEYS_KEPT,
    EVERY_ROW,
    ROWS_PER_FETCH,
    Condition,
    Expression,
    ListedKeys,
    TableShape,
    aligned,
    encoded,
    read_in_key_order,
    require_same_migrations,
    table_shapes,
)
from shiro_mlops.raw_import.ingestion_tables import INGESTION_TABLES
from shiro_mlops.raw_import.ledger import LEDGER_TABLE
from shiro_mlops.raw_import.status import STATUS_TABLE

_UNIT_BATCH_TABLE = "raw_taipower_unit_generation_batch"
_UNIT_TABLE = "raw_taipower_unit_generation_snapshot"
_WHOLE_RESPONSES_PER_FETCH = 10
"""A whole response can take megabytes; the other rows are small."""


class ComparisonMode(StrEnum):
    """Which databases are compared, and so which differences between them are expected."""

    STRICT = "strict"
    """Both were written by the import: nothing may differ, and the ledgers must agree."""
    CUTOVER = "cutover"
    """The host's own ingestion wrote the baseline; the candidate was rebuilt from S3."""


class Problem(StrEnum):
    """What is wrong with one key; any of them fails the comparison."""

    ONLY_IN_BASELINE = "only in the baseline"
    ONLY_IN_CANDIDATE = "only in the candidate"
    VALUES = "values differ"
    CREATED_AT = "created_at differs"


class ExpectedDifference(StrEnum):
    """What cutover mode converts or leaves out before it compares; none of them is a failure."""

    UNIT_BATCH_CREATED_AT = "created_at taken from the earliest unit row of the slot"
    OBSERVATION_BATCH_KEY = "fetched_at taken from created_at"
    RELEASE_FETCHED_AT = "fetched_at not compared"
    WHOLE_RESPONSE = "raw_payload not compared"
    ROW_FETCH_TIME = "row fetch times not compared"


@dataclass(frozen=True)
class Content:
    """How many rows one side compared, and the SHA-256 over all of them as compared."""

    rows: int
    sha256: str


@dataclass(frozen=True)
class TableComparison:
    """One table of both sides. ``conversions`` count the rows each expected difference affected."""

    table: str
    baseline: Content
    candidate: Content
    problems: Mapping[Problem, ListedKeys]
    conversions: Mapping[ExpectedDifference, int]

    @property
    def passed(self) -> bool:
        return not any(listed.count for listed in self.problems.values())

    @property
    def nothing_compared(self) -> bool:
        """Neither side had a row in the range, so passing says nothing about this table."""
        return not self.baseline.rows and not self.candidate.rows


@dataclass(frozen=True)
class TableReport:
    """Every compared table. Comparing no data row at all fails; one table without rows does not."""

    tables: tuple[TableComparison, ...]

    @property
    def passed(self) -> bool:
        return not self.nothing_compared and all(table.passed for table in self.tables)

    @property
    def nothing_compared(self) -> bool:
        """No data table had a row. The ledger does not count: it can hold objects without rows."""
        return all(table.nothing_compared for table in self.tables if table.table != LEDGER_TABLE)


def compare_ingestion_tables(
    baseline: Engine,
    candidate: Engine,
    *,
    mode: ComparisonMode = ComparisonMode.STRICT,
    before: datetime | None = None,
    keys_kept: int = DEFAULT_KEYS_KEPT,
) -> TableReport:
    """Align every ingestion table of the two databases by primary key and compare each row.

    With ``before``, a Taiwan-local instant, each side leaves out its rows whose ``created_at``,
    and its ledger rows whose fetch time, is not earlier. A problem lists its first
    ``keys_kept`` keys and counts all of them.

    Raises
    ------
    SchemaMigrationMismatchError
        If the two databases record different schema migrations.
    """
    not_compared = {STATUS_TABLE} if mode is ComparisonMode.STRICT else {STATUS_TABLE, LEDGER_TABLE}
    with read_only(baseline) as of_baseline, read_only(candidate) as of_candidate:
        require_same_migrations(of_baseline, of_candidate)
        return TableReport(
            tuple(
                _compare_table(of_baseline, of_candidate, _rules(table, mode, before), keys_kept)
                for table in INGESTION_TABLES
                if table not in not_compared
            )
        )


@dataclass(frozen=True)
class _Replacement:
    """A baseline column that ``sql`` over ``source`` gives another value than the stored one."""

    difference: ExpectedDifference
    column: str
    source: str
    sql: str


@dataclass(frozen=True)
class _Rules:
    """How one table is compared: in which range, and what of it is left out or replaced."""

    table: str
    before: datetime | None
    never_compared: frozenset[str] = frozenset()
    time_column: str = "created_at"
    left_out: Mapping[str, ExpectedDifference] = field(default_factory=dict)
    replacement: _Replacement | None = None

    @property
    def differences(self) -> list[ExpectedDifference]:
        replaced = [] if self.replacement is None else [self.replacement.difference]
        return [*replaced, *dict.fromkeys(self.left_out.values())]


_REPLACEMENTS = {
    _UNIT_BATCH_TABLE: _Replacement(
        ExpectedDifference.UNIT_BATCH_CREATED_AT,
        column="created_at",
        source=(
            f"(SELECT header.*, units.first_created_at FROM {_UNIT_BATCH_TABLE} AS header "
            "LEFT JOIN (SELECT observed_at AS slot, MIN(created_at) AS first_created_at "
            f"FROM {_UNIT_TABLE} GROUP BY observed_at) AS units "
            "ON units.slot = header.observed_at) AS converted"
        ),
        sql="first_created_at",
    ),
    CWA_OBSERVATION_BATCH_TABLE: _Replacement(
        ExpectedDifference.OBSERVATION_BATCH_KEY,
        column="fetched_at",
        source=CWA_OBSERVATION_BATCH_TABLE,
        sql="COALESCE(created_at, fetched_at)",
    ),
}


def _rules(table: str, mode: ComparisonMode, before: datetime | None) -> _Rules:
    if table == LEDGER_TABLE:
        about_the_import = frozenset({"imported_at"})
        return _Rules(table, before, never_compared=about_the_import, time_column="fetched_at")
    if mode is ComparisonMode.STRICT:
        return _Rules(table, before)
    left_out = dict.fromkeys(
        ROW_FETCH_TIME_COLUMNS.get(table, ()), ExpectedDifference.ROW_FETCH_TIME
    )
    if table in WHOLE_RESPONSE_TABLES:
        left_out["raw_payload"] = ExpectedDifference.WHOLE_RESPONSE
    if table == CWA_FORECAST_RELEASE_TABLE:
        left_out["fetched_at"] = ExpectedDifference.RELEASE_FETCHED_AT
    return _Rules(table, before, left_out=left_out, replacement=_REPLACEMENTS.get(table))


def _compare_table(
    baseline: Connection, candidate: Connection, rules: _Rules, keys_kept: int
) -> TableComparison:
    of_baseline, of_candidate = table_shapes(baseline, candidate, rules.table)
    comparison = _RowComparison(of_baseline, rules, keys_kept)
    for left, right in aligned(
        _rows(baseline, of_baseline, rules, rules.replacement),
        _rows(candidate, of_candidate, rules, None),
    ):
        comparison.add(left, right)
    return comparison.result()


def _compared_columns(shape: TableShape, rules: _Rules) -> list[str]:
    """In name order: a migrated table can hold its columns in another order than a new one."""
    return sorted(set(shape.columns) - {*shape.key, *rules.never_compared, *rules.left_out})


class _ComparedRow(NamedTuple):
    """A row's key, the values compared, those left out, and the stored value one replaced."""

    key: tuple[Any, ...]
    compared: tuple[Any, ...]
    left_out: tuple[Any, ...]
    replaced: tuple[Any, ...]


_IS_KEPT = Expression("raw_payload IS NOT NULL", bool)


def _rows(
    connection: Connection, shape: TableShape, rules: _Rules, replacement: _Replacement | None
) -> Iterator[_ComparedRow]:
    read, source, replaced = dict(shape.columns), shape.name, list[Expression]()
    if replacement is not None:
        source, replaced = replacement.source, [read[replacement.column]]
        read[replacement.column] = shape.computed(replacement.column, replacement.sql)
    columns = _compared_columns(shape, rules)
    compared = [read[column] for column in columns]
    left_out = [
        _IS_KEPT if difference is ExpectedDifference.WHOLE_RESPONSE else read[column]
        for column, difference in rules.left_out.items()
    ]
    reads_whole_responses = rules.table in WHOLE_RESPONSE_TABLES and "raw_payload" in columns
    for key, values in read_in_key_order(
        connection,
        source,
        key=[read[column] for column in shape.key],
        values=[*compared, *left_out, *replaced],
        condition=_in_range(rules.before, read[rules.time_column].sql),
        rows_per_fetch=_WHOLE_RESPONSES_PER_FETCH if reads_whole_responses else ROWS_PER_FETCH,
    ):
        rest = iter(values)
        yield _ComparedRow(
            key,
            tuple(islice(rest, len(compared))),
            tuple(islice(rest, len(left_out))),
            tuple(rest),
        )


def _in_range(before: datetime | None, time: str) -> Condition:
    """A row without its time is in every range: nothing shows that it came later."""
    if before is None:
        return EVERY_ROW
    earlier = window_before(time, before, param="range")
    return Condition(sql=f"({earlier.sql} OR {time} IS NULL)", params=earlier.params)


@dataclass
class _Tally:
    rows: int = 0
    digest: "hashlib._Hash" = field(default_factory=hashlib.sha256)

    def add(self, row: bytes) -> None:
        self.rows += 1
        self.digest.update(row + b"\n")

    def content(self) -> Content:
        return Content(self.rows, self.digest.hexdigest())


class _RowComparison:
    """Collects what the aligned rows of one table show, without keeping the rows."""

    def __init__(self, shape: TableShape, rules: _Rules, keys_kept: int) -> None:
        self._shape = shape
        self._rules = rules
        self._compared = _compared_columns(shape, rules)
        self._baseline, self._candidate = _Tally(), _Tally()
        self._problems = {problem: ListedKeys(keys_kept) for problem in Problem}
        self._conversions = dict.fromkeys(rules.differences, 0)

    def add(self, left: _ComparedRow | None, right: _ComparedRow | None) -> None:
        in_baseline = self._tally(self._baseline, left)
        in_candidate = self._tally(self._candidate, right)
        if left is not None:
            self._count_replaced(left)
        if left is not None and right is not None:
            self._count_left_out(left, right)
            if in_baseline != in_candidate:
                self._add_differing(left, right)
        elif left is not None:
            self._problems[Problem.ONLY_IN_BASELINE].add(self._shape.key, left.key)
        elif right is not None:
            self._problems[Problem.ONLY_IN_CANDIDATE].add(self._shape.key, right.key)

    def _tally(self, side: _Tally, row: _ComparedRow | None) -> bytes | None:
        if row is None:
            return None
        content = encoded((*row.key, *row.compared))
        side.add(content)
        return content

    def _count_replaced(self, left: _ComparedRow) -> None:
        replacement = self._rules.replacement
        if replacement is None:
            return
        if replacement.column in self._shape.key:
            used = left.key[self._shape.key.index(replacement.column)]
        else:
            used = left.compared[self._compared.index(replacement.column)]
        if (used,) != left.replaced:
            self._conversions[replacement.difference] += 1

    def _count_left_out(self, left: _ComparedRow, right: _ComparedRow) -> None:
        """Count the row once for each difference, however many of its columns show it."""
        affected = set[ExpectedDifference]()
        for difference, ours, theirs in zip(
            self._rules.left_out.values(), left.left_out, right.left_out, strict=True
        ):
            if difference is ExpectedDifference.WHOLE_RESPONSE:
                differs = ours or theirs
            else:
                differs = ours != theirs
            if differs:
                affected.add(difference)
        for difference in affected:
            self._conversions[difference] += 1

    def _add_differing(self, left: _ComparedRow, right: _ComparedRow) -> None:
        differing = [
            column
            for column, *values in zip(self._compared, left.compared, right.compared, strict=True)
            if encoded(values[:1]) != encoded(values[1:])
        ]
        values = [column for column in differing if column != "created_at"]
        if values:
            self._problems[Problem.VALUES].add(self._shape.key, left.key, values)
        if "created_at" in differing:
            self._problems[Problem.CREATED_AT].add(self._shape.key, left.key)

    def result(self) -> TableComparison:
        return TableComparison(
            self._rules.table,
            self._baseline.content(),
            self._candidate.content(),
            self._problems,
            self._conversions,
        )
