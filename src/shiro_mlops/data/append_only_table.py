"""Writes and reads of the append-only platform record tables (ADR-0020 §2.4).

The database rejects UPDATE and DELETE on these tables (``shiro_mlops.core.schema_migrations``,
``_reject_row_changes``), so their stores only insert rows and select them in ``id``
order. Each store keeps its own mapping between its record and the table's columns.
The table and its columns are fixed when the store is built and quoted by SQLAlchemy;
a read filters only by equality on those columns, with every value a bound parameter.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Generic, TypeVar

from sqlalchemy import RowMapping, Select, column, insert, select, table
from sqlalchemy.engine import Engine

Record = TypeVar("Record")


class AppendOnlyTable(Generic[Record]):
    """One append-only table: ``insert`` returns the new row's ``id``; reads go by ``id``.

    ``from_row`` turns a selected row, which has ``id`` and every column, into the
    store's record.
    """

    def __init__(
        self,
        engine: Engine,
        name: str,
        columns: tuple[str, ...],
        from_row: Callable[[RowMapping], Record],
    ) -> None:
        self._engine = engine
        self._columns = columns
        self._table = table(name, column("id"), *(column(name) for name in columns))
        self._from_row = from_row

    def insert(self, values: Mapping[str, Any]) -> int:
        """Write one row, ``values`` keyed by column; return its ``id``."""
        statement = (
            insert(self._table)
            .values({name: values[name] for name in self._columns})
            .returning(self._table.c.id)
        )
        with self._engine.begin() as connection:
            row_id = connection.execute(statement).scalar_one()
        return int(row_id)

    def select(self, **equal_to: object) -> tuple[Record, ...]:
        """The rows whose columns equal ``equal_to``, oldest first; all rows without it."""
        return self._read(self._matching(equal_to).order_by(self._table.c.id))

    def newest(self, **equal_to: object) -> Record | None:
        """The newest row whose columns equal ``equal_to``; ``None`` when none does."""
        rows = self._read(self._matching(equal_to).order_by(self._table.c.id.desc()).limit(1))
        return rows[0] if rows else None

    def _matching(self, equal_to: Mapping[str, object]) -> Select[Any]:
        """Select ``id`` and every column; a name the table was not built with raises ``KeyError``."""
        conditions = [self._table.c[name] == value for name, value in equal_to.items()]
        return select(self._table).where(*conditions)

    def _read(self, statement: Select[Any]) -> tuple[Record, ...]:
        with self._engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        return tuple(self._from_row(row) for row in rows)
