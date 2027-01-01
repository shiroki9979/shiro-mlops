"""The servability report log: one append-only row per servability check the platform ran."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.servability_report_store import ServabilityCheck, ServabilityReportStore

TASK = "sample_task"
SHA = "a" * 64
VIOLATION = {
    "rule": "servability-horizon-too-short",
    "path": "max_horizon_hours",
    "message": "declares 24 hours, the contract commits to 168",
}


def _check(*, servable: bool, violations: tuple = ()) -> ServabilityCheck:
    return ServabilityCheck(
        task_id=TASK,
        model_sha256=SHA,
        provenance=Provenance.PLATFORM,
        servable=servable,
        stage="static" if violations else "inference",
        violations=violations,
        platform_commit="c" * 40,
        checked_at=datetime(2026, 12, 2, 0, 10),
    )


def test_a_failed_check_keeps_its_violations(sqlite_engine: Engine) -> None:
    store = ServabilityReportStore(sqlite_engine)

    recorded = store.append(_check(servable=False, violations=(VIOLATION,)))

    assert store.for_model(TASK, SHA) == (recorded,)
    assert recorded.check == _check(servable=False, violations=(VIOLATION,))


def test_checks_of_one_model_read_oldest_first(sqlite_engine: Engine) -> None:
    store = ServabilityReportStore(sqlite_engine)
    first = store.append(_check(servable=False, violations=(VIOLATION,)))
    second = store.append(_check(servable=True))

    assert store.for_model(TASK, SHA) == (first, second)
    assert store.for_model(TASK, "b" * 64) == ()


def test_a_recorded_check_is_stamped_by_the_store_clock(sqlite_engine: Engine) -> None:
    store = ServabilityReportStore(sqlite_engine, clock=lambda: datetime(2026, 12, 2, 0, 10))

    recorded = store.record(
        TASK,
        SHA,
        provenance=Provenance.PLATFORM,
        stage="static",
        violations=(VIOLATION,),
        platform_commit="c" * 40,
    )

    assert recorded.check == _check(servable=False, violations=(VIOLATION,))


@pytest.mark.parametrize(
    "statement", ["UPDATE servability_report SET servable = 1", "DELETE FROM servability_report"]
)
def test_servability_reports_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    ServabilityReportStore(sqlite_engine).append(_check(servable=False, violations=(VIOLATION,)))

    with pytest.raises(DatabaseError, match="servability_report is append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))
