"""Upserts of the ingestion tables, whose rows depend only on which responses were fetched when.

A row takes its values from the response fetched last and its ``created_at``, the knowledge time
(知悉時間, ADR-0018), from the one fetched first, so writing the same responses in any order, or
again, leaves the same rows. The caller states each response's fetch time (抓取時刻); nothing here
reads the clock.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from shiro_mlops.core.storage_time import to_storage_time


@dataclass(frozen=True)
class FetchedTable:
    """An ingestion table: its key, the values a response replaces together, and the exceptions.

    An empty value never replaces a column in ``latest_non_null``: each of them holds the value
    of the last response that had one, whose fetch time is kept in ``<column>_fetched_at``.
    """

    name: str
    key: tuple[str, ...]
    values: tuple[str, ...]
    latest_non_null: tuple[str, ...] = ()

    def upsert(
        self, conn: Connection, rows: Sequence[Mapping[str, Any]], *, fetched_at: datetime
    ) -> None:
        """Write the rows one response fetched at the Taiwan-local ``fetched_at`` holds.

        ``rows`` carry the key and value columns in storage form. A response fetched before the
        one a row's values came from leaves them; one fetched at the same instant replaces them,
        so a corrected parse of the same response takes effect. A row stored before fetch times
        were recorded has none and counts as fetched before any other.
        """
        fetch_time = to_storage_time(fetched_at)
        records = [
            {
                **row,
                "fetched_at": fetch_time,
                "created_at": fetch_time,
                **{
                    _fetch_time_of(column): None if row[column] is None else fetch_time
                    for column in self.latest_non_null
                },
            }
            for row in rows
        ]
        if records:
            conn.execute(text(self._upsert_sql()), records)

    def _upsert_sql(self) -> str:
        assignments = [
            *(self._latest(column, "fetched_at") for column in self._replaced_together()),
            *(
                self._latest(assigned, _fetch_time_of(column))
                for column in self.latest_non_null
                for assigned in (column, _fetch_time_of(column))
            ),
            self._earliest_created_at(),
        ]
        columns = self._columns()
        return f"""
            INSERT INTO {self.name} ({", ".join(columns)})
            VALUES ({", ".join(f":{column}" for column in columns)})
            ON CONFLICT ({", ".join(self.key)}) DO UPDATE SET
                {", ".join(assignments)}
        """

    def _replaced_together(self) -> tuple[str, ...]:
        return self.values if "fetched_at" in self.key else (*self.values, "fetched_at")

    def _columns(self) -> list[str]:
        value_fetch_times = (_fetch_time_of(column) for column in self.latest_non_null)
        columns = (*self.key, *self._replaced_together(), *self.latest_non_null)
        return [*columns, *value_fetch_times, "created_at"]

    def _latest(self, column: str, fetch_time: str) -> str:
        """Take the written value unless the stored one was fetched later or the written is empty."""
        stored, written = f"{self.name}.{fetch_time}", f"EXCLUDED.{fetch_time}"
        return (
            f"{column} = CASE WHEN {written} IS NOT NULL AND ({stored} IS NULL "
            f"OR {written} >= {stored}) THEN EXCLUDED.{column} ELSE {self.name}.{column} END"
        )

    # WHY-NOT(_earliest_created_at): 不用 LEAST／MIN。SQLite 沒有 LEAST，且它的 MIN 遇到 NULL 回傳
    # NULL，PostgreSQL 的 LEAST 則略過 NULL；CASE 在兩者結果相同。
    def _earliest_created_at(self) -> str:
        stored = f"{self.name}.created_at"
        return (
            f"created_at = CASE WHEN {stored} <= EXCLUDED.created_at "
            f"THEN {stored} ELSE EXCLUDED.created_at END"
        )


def _fetch_time_of(column: str) -> str:
    return f"{column}_fetched_at"
