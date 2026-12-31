"""Opt-in acceptance of the imports at the start of a run against a local TimescaleDB (#594).

Every test empties the ingestion tables, so each runs in a schema of its own.
"""

import os
from collections.abc import Iterator
from datetime import date, datetime

import pytest
from dagster import DagsterInstance
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.raw_import.run_start import AttemptOutcome, import_at_run_start
from shiro_mlops.raw_import.status import ImportState, read_import_records
from tests.raw_import_objects import OBSERVATIONS, REGIONS, FakeObjects, one_object_of_every_source
from tests.run_start_imports import Waiting
from tests.scenarios.derivation_after_import import SCENARIOS, run_scenario

TIMESCALE_INTEGRATION_URI_ENV = "TIMESCALE_INTEGRATION_URI"
SCHEMA = "run_start_import_acceptance"


@pytest.fixture
def engine() -> Iterator[Engine]:
    uri = os.getenv(TIMESCALE_INTEGRATION_URI_ENV)
    if uri is None:
        pytest.skip(f"Set {TIMESCALE_INTEGRATION_URI_ENV} to run TimescaleDB integration tests.")
    owner = get_timescale_engine(uri)
    isolated = get_timescale_engine(
        uri, connect_args={"options": f"-c search_path={SCHEMA},public -c timezone=Asia/Taipei"}
    )
    try:
        with owner.begin() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
            connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            connection.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        ensure_timescale_hypertables(isolated)
        yield isolated
    finally:
        isolated.dispose()
        with owner.begin() as connection:
            connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        owner.dispose()


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_derivation_after_import_on_timescaledb(
    scenario: str, engine: Engine, dagster_instance: DagsterInstance
) -> None:
    run_scenario(scenario, engine, dagster_instance)


def test_a_source_recovers_between_attempts_and_the_day_is_compared_once_on_timescaledb(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored comparison time comes back with the session's offset; its Taiwan date counts."""
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")
    objects = FakeObjects(failing_listings={OBSERVATIONS})
    objects.add(*one_object_of_every_source())
    waiting = Waiting(then=lambda count: objects.failing_listings.clear())
    just_after_midnight = datetime(2026, 12, 21, 0, 5)

    def run(day: date) -> list[bool]:
        imported = import_at_run_start(
            engine,
            reads=[REGIONS, OBSERVATIONS],
            full_comparison_day=day,
            objects=objects,
            clock=lambda: just_after_midnight,
            sleep=waiting.sleep,
        )
        assert imported is not None and imported.unverified() == ()
        assert {attempt.outcome for attempt in imported.attempts} == {AttemptOutcome.COMPLETED}
        return [attempt.full_comparison for attempt in imported.attempts]

    assert run(date(2026, 12, 21)) == [True, True]
    assert waiting.waits == [10]
    assert run(date(2026, 12, 21)) == [False]
    assert run(date(2026, 12, 22)) == [True]
    records = read_import_records(engine).values()
    assert {r.status and r.status.state for r in records} == {ImportState.VERIFIED}
