"""Comparisons of two SQLite databases' ingestion tables.

tests/integration/test_timescaledb_ingestion_comparison.py runs the same scenarios on TimescaleDB.
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.ingestion_comparison.tables import compare_ingestion_tables
from shiro_mlops.raw_import.ingestion_tables import INGESTION_TABLES
from tests.raw_import_objects import one_object_of_every_source
from tests.scenarios.ingestion_comparison import SCENARIOS, Databases, import_both
from tests.source_scan import SRC_DIR


@pytest.fixture
def databases(tmp_path: Path) -> Iterator[Databases]:
    engines = [get_timescale_engine(f"sqlite:///{tmp_path / name}.db") for name in ("a", "b")]
    for engine in engines:
        ensure_timescale_hypertables(engine)
    yield Databases(*engines)
    for engine in engines:
        engine.dispose()


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ingestion_comparison(scenario: str, databases: Databases) -> None:
    SCENARIOS[scenario](databases)


def _jsonb_columns(engine: Engine) -> list[tuple[str, str]]:
    """Every JSONB column the DDL declares in a compared table and no migration dropped."""
    ddl = (SRC_DIR / "shiro_mlops/core/sql/01_init_hypertables.sql").read_text(encoding="utf-8")
    tables = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", ddl, re.DOTALL)
    return [
        (table, column)
        for table, body in tables
        if table in INGESTION_TABLES
        for column in re.findall(r"^\s*(\w+) JSONB\b", body, re.MULTILINE)
        if column in {stored["name"] for stored in inspect(engine).get_columns(table)}
    ]


def test_every_jsonb_column_is_compared_by_content_on_sqlite(databases: Databases) -> None:
    """SQLite declares these as text, so the comparison names them itself and can miss one."""
    import_both(databases, one_object_of_every_source())
    columns = _jsonb_columns(databases.baseline)
    assert len(columns) == 8
    written = {databases.baseline: '{"a": 1, "b": 2}', databases.candidate: '{"b":2,"a":1}'}
    for engine, document in written.items():
        with engine.begin() as connection:
            for table, column in columns:
                connection.execute(text(f"UPDATE {table} SET {column} = :it"), {"it": document})

    report = compare_ingestion_tables(databases.baseline, databases.candidate)

    assert [table.table for table in report.tables if not table.passed] == []
