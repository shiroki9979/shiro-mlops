"""Reads two databases in one shared row order, so they compare without being held in memory.

Values come back in one form whichever database holds them: instants as aware UTC, numbers as
floats, and JSON as text with sorted keys.
"""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, NamedTuple, Protocol, TypeVar

from sqlalchemy import inspect, text, types
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.schema_migrations import SCHEMA_MIGRATION_TABLE
from shiro_mlops.core.storage_time import TAIWAN

ROWS_PER_FETCH = 2000
DEFAULT_KEYS_KEPT = 20

_JSON_COLUMNS = frozenset({"raw_payload", "missing_station_ids", "missing_geocodes", "warnings"})
"""SQLite stores JSON as plain text, so its schema does not tell these from other text."""


class SchemaMigrationMismatchError(RuntimeError):
    """The two databases record different schema migrations, so their rows do not compare."""


@contextmanager
def read_only(engine: Engine) -> Iterator[Connection]:
    """One consistent snapshot of the database, on a connection that refuses every write."""
    with engine.connect() as connection:
        if connection.dialect.name != "sqlite":
            connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            yield connection
            return
        connection.exec_driver_sql("PRAGMA query_only = ON")
        try:
            connection.exec_driver_sql("BEGIN")
            yield connection
        finally:
            connection.rollback()
            connection.exec_driver_sql("PRAGMA query_only = OFF")


def require_same_migrations(baseline: Connection, candidate: Connection) -> None:
    """Refuse two databases whose recorded schema migrations differ."""
    of_baseline, of_candidate = _migrations(baseline), _migrations(candidate)
    if of_baseline != of_candidate:
        raise SchemaMigrationMismatchError(
            "The two databases record different schema migrations; "
            f"only the baseline: {sorted(of_baseline - of_candidate)}; "
            f"only the candidate: {sorted(of_candidate - of_baseline)}"
        )


def _migrations(connection: Connection) -> set[str]:
    return set(connection.execute(text(f"SELECT id FROM {SCHEMA_MIGRATION_TABLE}")).scalars())


@dataclass(frozen=True)
class Condition:
    """Which rows to read, and the storage-form values the SQL binds."""

    sql: str = "1=1"
    params: Mapping[str, Any] = field(default_factory=dict)


EVERY_ROW = Condition()


@dataclass(frozen=True)
class Expression:
    """A selected SQL expression and how its values are brought to the one form compared."""

    sql: str
    read: Callable[[Any], Any]
    is_text: bool = False


@dataclass(frozen=True)
class TableShape:
    """A table's primary key and columns as one database declares them."""

    name: str
    key: tuple[str, ...]
    columns: Mapping[str, Expression]

    def computed(self, column: str, sql: str) -> Expression:
        """``sql`` in place of the stored column, read as the column is."""
        return Expression(sql, self.columns[column].read, self.columns[column].is_text)


def table_shapes(
    baseline: Connection, candidate: Connection, table: str
) -> tuple[TableShape, TableShape]:
    """The table on both sides, which must agree on its key and columns."""
    of_baseline, of_candidate = _shape(baseline, table), _shape(candidate, table)
    if of_baseline.key != of_candidate.key or set(of_baseline.columns) != set(of_candidate.columns):
        raise SchemaMigrationMismatchError(
            f"{table} has another key or other columns in the two databases, "
            "although they record the same schema migrations"
        )
    return of_baseline, of_candidate


def _shape(connection: Connection, table: str) -> TableShape:
    inspector = inspect(connection)
    return TableShape(
        name=table,
        key=tuple(inspector.get_pk_constraint(table)["constrained_columns"]),
        columns={
            column["name"]: _stored(column["name"], column["type"])
            for column in inspector.get_columns(table)
        },
    )


def _stored(name: str, declared: types.TypeEngine[Any]) -> Expression:
    if name in _JSON_COLUMNS or isinstance(declared, types.JSON):
        return Expression(f"CAST({name} AS TEXT)", _json)
    if isinstance(declared, types.DateTime):
        return Expression(name, _instant)
    if isinstance(declared, types.Date):
        return Expression(name, _date)
    if isinstance(declared, types.Float):
        return Expression(name, _float)
    return Expression(name, _unchanged, is_text=isinstance(declared, types.String))


def _instant(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    stored = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stored.replace(tzinfo=UTC) if stored.tzinfo is None else stored.astimezone(UTC)


def _date(value: str | date | None) -> str | None:
    return value.isoformat() if isinstance(value, date) else value


def _float(value: float | None) -> float | None:
    """The number as a float, with one zero: SQLite does not keep the sign of a negative one."""
    return None if value is None else float(value) + 0.0


def _json(value: str | None) -> str | None:
    """The document as text that depends on neither key order nor how a number was written."""
    if value is None:
        return None
    document = json.loads(value, parse_float=_json_number)
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def _json_number(literal: str) -> int | float:
    number = Decimal(literal)
    return int(number) if number == number.to_integral_value() else float(number)


def _unchanged(value: Any) -> Any:
    return value


class Row(NamedTuple):
    """A row's key, which orders it, and the other values read with it."""

    key: tuple[Any, ...]
    values: tuple[Any, ...]


def read_in_key_order(
    connection: Connection,
    source: str,
    *,
    key: Sequence[Expression],
    values: Sequence[Expression],
    condition: Condition = EVERY_ROW,
    one_row_per_key: bool = False,
    rows_per_fetch: int = ROWS_PER_FETCH,
) -> Iterator[Row]:
    """Stream ``source`` in an order both dialects share; ``one_row_per_key`` groups by the key."""
    selected = (*key, *values)
    grouping = f"GROUP BY {', '.join(part.sql for part in key)}" if one_row_per_key else ""
    statement = text(
        f"SELECT {', '.join(f'{part.sql} AS c{at}' for at, part in enumerate(selected))} "
        f"FROM {source} WHERE {condition.sql} {grouping} "
        f"ORDER BY {', '.join(_ordering(part, connection) for part in key)}"
    )
    streamed = connection.execution_options(stream_results=True, yield_per=rows_per_fetch)
    readers = [part.read for part in selected]
    previous: tuple[Any, ...] | None = None
    for stored in streamed.execute(statement, condition.params):
        row = tuple(read(value) for read, value in zip(readers, stored, strict=True))
        current = Row(row[: len(key)], row[len(key) :])
        if previous is not None and current.key < previous:
            raise RuntimeError(f"{source} was not read in key order at {current.key}")
        previous = current.key
        yield current


def _ordering(part: Expression, connection: Connection) -> str:
    # WHY-NOT(is_text): not the database's own collation. It orders text by language rules that
    # neither SQLite nor Python shares, and the two sides would then be aligned on wrong rows.
    byte_order = part.is_text and connection.dialect.name != "sqlite"
    return f'{part.sql} COLLATE "C"' if byte_order else part.sql


class Keyed(Protocol):
    @property
    def key(self) -> tuple[Any, ...]: ...


K = TypeVar("K", bound=Keyed)


def aligned(baseline: Iterator[K], candidate: Iterator[K]) -> Iterator[tuple[K | None, K | None]]:
    """Pair the rows of two streams in key order; a key on one side only is paired with ``None``."""
    left, right = next(baseline, None), next(candidate, None)
    while left is not None or right is not None:
        if right is None or (left is not None and left.key < right.key):
            yield left, None
            left = next(baseline, None)
        elif left is None or right.key < left.key:
            yield None, right
            right = next(candidate, None)
        else:
            yield left, right
            left, right = next(baseline, None), next(candidate, None)


def encoded(values: Sequence[Any]) -> bytes:
    """Bytes that are equal exactly when the values are, NULL being equal only to NULL."""
    return json.dumps(values, separators=(",", ":"), default=datetime.isoformat).encode()


@dataclass
class ListedKeys:
    """How many keys there were in all, and the first ``kept`` of them written out."""

    kept: int
    count: int = 0
    keys: list[str] = field(default_factory=list)

    def add(self, names: Sequence[str], key: Sequence[Any], differing: Sequence[str] = ()) -> None:
        """Count a key; ``differing`` names the columns whose values differ, never the values."""
        self.count += 1
        if len(self.keys) < self.kept:
            written = " ".join(
                f"{name}={written_value(value)}" for name, value in zip(names, key, strict=True)
            )
            self.keys.append(f"{written} ({', '.join(differing)})" if differing else written)


def written_value(value: Any) -> str:
    """Instants are written in Taiwan-local time with their offset."""
    return (
        value.astimezone(TAIWAN).isoformat(sep=" ") if isinstance(value, datetime) else str(value)
    )
