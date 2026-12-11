"""``AppendOnlyTable``: fixed table and columns, equality conditions bound as parameters."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from shiro_mlops.data.append_only_table import AppendOnlyTable

COLUMNS = ("task_id", "note")


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'records.db'}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE record (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, note TEXT)"
            )
        )
    yield engine
    engine.dispose()


def _note(row: Any) -> tuple[int, str, str]:
    return int(row["id"]), row["task_id"], row["note"]


@pytest.fixture
def table(engine: Engine) -> AppendOnlyTable[tuple[int, str, str]]:
    return AppendOnlyTable(engine, "record", COLUMNS, _note)


def test_insert_returns_ids_and_select_reads_matching_rows_oldest_first(
    table: AppendOnlyTable[tuple[int, str, str]],
) -> None:
    first = table.insert({"task_id": "a", "note": "one"})
    table.insert({"task_id": "b", "note": "two"})
    third = table.insert({"task_id": "a", "note": "three"})

    assert table.select(task_id="a") == ((first, "a", "one"), (third, "a", "three"))
    assert table.select(task_id="a", note="three") == ((third, "a", "three"),)
    assert [row[0] for row in table.select()] == [first, first + 1, third]


def test_newest_is_the_last_matching_row_or_none(
    table: AppendOnlyTable[tuple[int, str, str]],
) -> None:
    assert table.newest() is None
    table.insert({"task_id": "a", "note": "one"})
    latest = table.insert({"task_id": "a", "note": "two"})
    table.insert({"task_id": "b", "note": "three"})

    assert table.newest(task_id="a") == (latest, "a", "two")
    assert table.newest(task_id="c") is None


def test_a_condition_value_is_bound_not_spliced_into_the_sql(
    table: AppendOnlyTable[tuple[int, str, str]],
) -> None:
    table.insert({"task_id": "a", "note": "one"})

    assert table.select(task_id="x' OR '1' = '1") == ()


def test_a_condition_on_a_column_the_table_was_not_built_with_is_rejected(
    table: AppendOnlyTable[tuple[int, str, str]],
) -> None:
    with pytest.raises(KeyError):
        table.select(**{"1 = 1 OR task_id": "a"})
