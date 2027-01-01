"""Opt-in raw-response import acceptance against a local TimescaleDB (ADR-0021 §2.4).

Imports and rebuilds empty tables, so every test runs in a schema of its own.
"""

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.ledger import ImportLedger
from shiro_mlops.raw_import.lock import IMPORT_LOCK_KEY
from shiro_mlops.raw_import.status import ImportErrorKind, ImportState, read_import_records
from tests.raw_import_objects import (
    LOCATIONS,
    SOURCES,
    T0,
    UNITS,
    objects_holding,
    one_object_of_every_source,
    units,
)
from tests.scenarios.raw_import import SCENARIOS


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_import_on_timescaledb(scenario: str, import_timescaledb_engine: Engine) -> None:
    SCENARIOS[scenario](import_timescaledb_engine)


@pytest.mark.parametrize(
    ("remark", "described"),
    [("歲修" * 130, "DataError, SQLSTATE 22001"), ("歲修\0", "ValueError")],
    ids=["longer than its column", "NUL"],
)
def test_a_remark_timescaledb_cannot_store_stops_the_unit_source_alone(
    remark: str, described: str, import_timescaledb_engine: Engine
) -> None:
    """SQLite stores both, so only here do the real column and driver refuse them."""
    bad = units(T0 + timedelta(minutes=10), {"A": "10"}, remark=remark)
    objects = objects_holding([*one_object_of_every_source(), bad])

    import_raw_responses(import_timescaledb_engine, objects, locations=LOCATIONS)

    records = read_import_records(import_timescaledb_engine)
    assert {source_id: record.state for source_id, record in records.items()} == {
        **dict.fromkeys(SOURCES, ImportState.VERIFIED),
        UNITS: ImportState.INCONSISTENT,
    }
    status = records[UNITS].status
    assert status is not None and status.last_error is not None
    assert status.last_error.kind is ImportErrorKind.WRITE_FAILED
    assert status.last_error.message == f"cannot write the rows of {bad.key}: {described}"
    imported = ImportLedger(import_timescaledb_engine).entries_imported_after(None)
    assert {entry.key for entry in imported} == set(objects.objects) - {bad.key}


def test_a_terminated_session_ends_the_import_with_nothing_more_written(
    import_timescaledb_engine: Engine,
) -> None:
    """The advisory lock died with the session; a reconnected one would write without it."""
    objects = objects_holding(one_object_of_every_source())
    terminated: list[bool] = []

    def terminate(_: object) -> None:
        if len(objects.reads) != 2:
            return
        with import_timescaledb_engine.begin() as connection:
            terminated.extend(
                connection.execute(
                    text(
                        "SELECT pg_terminate_backend(pid, 5000) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND objid = :key AND granted"
                    ),
                    {"key": IMPORT_LOCK_KEY},
                ).scalars()
            )

    objects.before_read = terminate

    with pytest.raises(OperationalError):
        import_raw_responses(import_timescaledb_engine, objects, locations=LOCATIONS)

    assert terminated == [True]
    records = read_import_records(import_timescaledb_engine).values()
    assert [record.state for record in records] == ["verified"] * 2 + ["never_imported"] * 4
    assert import_raw_responses(
        import_timescaledb_engine,
        objects_holding(one_object_of_every_source()),
        locations=LOCATIONS,
    ).all_verified
