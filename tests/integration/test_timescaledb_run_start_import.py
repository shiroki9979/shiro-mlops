"""Opt-in acceptance of the imports at the start of a run against a local TimescaleDB (#594).

Every test empties the ingestion tables, so each runs in a schema of its own.
"""

from datetime import date, datetime

import pytest
from dagster import DagsterInstance
from sqlalchemy.engine import Engine

from shiro_mlops.raw_import.run_start import AttemptOutcome, import_at_run_start
from shiro_mlops.raw_import.status import ImportState, read_import_records
from tests.raw_import_objects import OBSERVATIONS, REGIONS, FakeObjects, one_object_of_every_source
from tests.run_start_imports import Waiting
from tests.scenarios.derivation_after_import import SCENARIOS, run_scenario


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_derivation_after_import_on_timescaledb(
    scenario: str, import_timescaledb_engine: Engine, dagster_instance: DagsterInstance
) -> None:
    run_scenario(scenario, import_timescaledb_engine, dagster_instance)


def test_a_source_recovers_between_attempts_and_the_day_is_compared_once_on_timescaledb(
    import_timescaledb_engine: Engine, s3_import_mode: None
) -> None:
    """The stored comparison time comes back with the session's offset; its Taiwan date counts."""
    objects = FakeObjects(failing_listings={OBSERVATIONS})
    objects.add(*one_object_of_every_source())
    waiting = Waiting(then=lambda count: objects.failing_listings.clear())
    just_after_midnight = datetime(2026, 12, 21, 0, 5)

    def run(day: date) -> list[bool]:
        imported = import_at_run_start(
            import_timescaledb_engine,
            reads=[REGIONS, OBSERVATIONS],
            full_comparison_day=day,
            objects=objects,
            clock=lambda: just_after_midnight,
            sleep=waiting.sleep,
        )
        assert imported.unverified() == ()
        assert {attempt.outcome for attempt in imported.attempts} == {AttemptOutcome.COMPLETED}
        return [attempt.full_comparison for attempt in imported.attempts]

    assert run(date(2026, 12, 21)) == [True, True]
    assert waiting.waits == [10]
    assert run(date(2026, 12, 21)) == [False]
    assert run(date(2026, 12, 22)) == [True]
    records = read_import_records(import_timescaledb_engine).values()
    assert {r.status and r.status.state for r in records} == {ImportState.VERIFIED}
