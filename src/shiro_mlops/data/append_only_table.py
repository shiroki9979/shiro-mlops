"""Writes and reads of the append-only platform record tables (ADR-0020 §2.4).

The database rejects UPDATE and DELETE on these tables (``shiro_mlops.core.schema_migrations``,
``_reject_row_changes``), so their stores only insert rows and select them in ``id``
order. Each store keeps its own mapping between its record and the table's columns.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import RowMapping, text
from sqlalchemy.engine import Engine


class AppendOnlyTable:
    """One append-only table: ``insert`` returns the new row's ``id``, ``rows`` reads them by ``id``."""

    def __init__(self, engine: Engine, name: str, columns: tuple[str, ...]) -> None:
        self._engine = engine
        self._name = name
        self._columns = columns

    def insert(self, values: Mapping[str, Any]) -> int:
        """Write one row, ``values`` keyed by column; return its ``id``."""
        placeholders = ", ".join(f":{column}" for column in self._columns)
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO {self._name} ({', '.join(self._columns)}) "
                    f"VALUES ({placeholders}) RETURNING id"
                ),
                dict(values),
            ).scalar_one()
        return int(row_id)

    def rows(
        self,
        where: str = "1 = 1",
        parameters: Mapping[str, Any] | None = None,
        *,
        newest_only: bool = False,
    ) -> Sequence[RowMapping]:
        """The rows matching ``where``, with ``id``: oldest first, or only the newest."""
        order = "ORDER BY id DESC LIMIT 1" if newest_only else "ORDER BY id"
        with self._engine.connect() as connection:
            return (
                connection.execute(
                    text(
                        f"SELECT id, {', '.join(self._columns)} FROM {self._name} "
                        f"WHERE {where} {order}"
                    ),
                    dict(parameters or {}),
                )
                .mappings()
                .all()
            )
