"""Opt-in backfill acceptance against a local TimescaleDB (ADR-0021 §2.10)."""

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import InternalError

from shiro_mlops.raw_backfill.rebuild import reading
from tests.backfill_rows import ingest_history
from tests.scenarios.raw_backfill import SCENARIOS, rebuilt


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_backfill_on_timescaledb(scenario: str, import_timescaledb_engine: Engine) -> None:
    SCENARIOS[scenario](import_timescaledb_engine)


def test_both_databases_give_the_same_objects(
    import_timescaledb_engine: Engine, sqlite_engine: Engine
) -> None:
    for engine in (import_timescaledb_engine, sqlite_engine):
        ingest_history(engine)

    assert rebuilt(import_timescaledb_engine) == rebuilt(sqlite_engine)


def test_the_source_connection_cannot_write_and_keeps_seeing_the_same_rows(
    import_timescaledb_engine: Engine,
) -> None:
    count = text("SELECT COUNT(*) FROM raw_taipower_supply_demand_snapshot")
    with reading(import_timescaledb_engine) as conn:
        before = conn.execute(count).scalar_one()
        ingest_history(import_timescaledb_engine)

        assert conn.execute(count).scalar_one() == before
        with pytest.raises(InternalError, match="read-only transaction"):
            conn.execute(text("DELETE FROM raw_taipower_supply_demand_snapshot"))
