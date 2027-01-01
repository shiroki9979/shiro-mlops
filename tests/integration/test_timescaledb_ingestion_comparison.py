"""Opt-in comparisons of two databases' ingestion tables against a local TimescaleDB (ADR-0021).

The scenarios assert the literals they assert on SQLite in tests/unit/test_ingestion_comparison.py.
"""

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.scenarios.ingestion_comparison import (
    SCENARIOS,
    Databases,
    text_keys_are_aligned_in_byte_order,
)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_two_timescaledb_databases_compare(
    scenario: str, import_timescaledb_engine: Engine, second_import_timescaledb_engine: Engine
) -> None:
    SCENARIOS[scenario](Databases(import_timescaledb_engine, second_import_timescaledb_engine))


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_sqlite_and_a_timescaledb_database_compare(
    scenario: str, sqlite_engine: Engine, import_timescaledb_engine: Engine
) -> None:
    """Equal rows give equal hashes across the two dialects, and their order is the same."""
    SCENARIOS[scenario](Databases(sqlite_engine, import_timescaledb_engine))


def test_a_database_that_orders_text_by_language_is_aligned_all_the_same(
    import_timescaledb_engine: Engine, second_import_timescaledb_engine: Engine
) -> None:
    """The image's own collation is already byte order, so one side is given a language's."""
    with import_timescaledb_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE raw_taipower_unit_generation_snapshot "
                'ALTER COLUMN unit_name TYPE VARCHAR(128) COLLATE "en-x-icu"'
            )
        )

    text_keys_are_aligned_in_byte_order(
        Databases(import_timescaledb_engine, second_import_timescaledb_engine)
    )
