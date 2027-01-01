"""Import states of a stack whose sources ended up in every way an import can leave them, and
imports that fail or complete after every source was verified."""

from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import.run_start import import_at_run_start
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    ImportErrorKind,
    ImportProblem,
    ImportState,
    ImportStatus,
    record_status,
)
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    OBSERVATIONS,
    REGIONS,
    T0,
    UNITS,
    FakeObjects,
    connection_lost_at_an_error,
    objects_holding,
    one_object_of_every_source,
    refuse_rows,
)

VERIFIED_AT = datetime(2026, 12, 20, 9, 5, 0)
FAILED_AT = datetime(2026, 12, 20, 10, 5, 0)


def import_status(
    state: ImportState = ImportState.VERIFIED,
    *,
    verified_at: datetime | None = VERIFIED_AT,
    error: ImportErrorKind | None = None,
    error_at: datetime = FAILED_AT,
    unparseable_count: int = 0,
) -> ImportStatus:
    """A source's state as the import persists it."""
    return ImportStatus(
        state=state,
        last_verified_at=verified_at,
        last_full_comparison_at=verified_at,
        last_full_comparison_passed=None if verified_at is None else True,
        last_error=None if error is None else ImportProblem(error_at, error, "why it failed"),
        unparseable_count=unparseable_count,
    )


def record_states(engine: Engine, states: dict[str, ImportStatus]) -> None:
    with engine.begin() as conn:
        for source_id, status in states.items():
            record_status(conn, source_id, status)


EVERY_STATE = {
    REGIONS: import_status(unparseable_count=2),
    UNITS: import_status(
        error=ImportErrorKind.READ_FAILED, error_at=datetime(2026, 12, 20, 8, 5, 0)
    ),
    OBSERVATIONS: import_status(ImportState.UNREACHABLE, error=ImportErrorKind.LISTING_FAILED),
    FORECAST_089: import_status(ImportState.INCONSISTENT, error=ImportErrorKind.OBJECT_CHANGED),
    FORECAST_091: import_status(
        ImportState.UNREACHABLE, verified_at=None, error=ImportErrorKind.READ_FAILED
    ),
}
"""Every source but the nationwide snapshot, which was never imported."""


def import_every_source(engine: Engine, at: datetime) -> None:
    """An import that verifies all six sources, ending at ``at``."""
    outcome = _import(engine, at, objects_holding(one_object_of_every_source()))
    assert outcome is AttemptOutcome.COMPLETED


def fail_for_want_of_a_key(engine: Engine, at: datetime) -> None:
    """An import with half of the data layer's key set, which therefore cannot run."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "DATA_AWS_ACCESS_KEY_ID", "AKIADATALAYER")
        outcome = _import(engine, at, None)
    assert outcome is AttemptOutcome.FAILED


def fail_when_the_database_does(engine: Engine, at: datetime) -> None:
    """An import that loses the database at its third source; the database then works again."""
    later = one_object_of_every_source(T0 + timedelta(hours=1))
    [refused] = [obj for obj in later if obj.metadata.source == UNITS]
    objects = objects_holding([*one_object_of_every_source(), *later])
    with pytest.MonkeyPatch.context() as patch, connection_lost_at_an_error(engine):
        refuse_rows(patch, refused)
        outcome = _import(engine, at, objects)
    assert outcome is AttemptOutcome.FAILED


FAILING_IMPORTS: dict[str, tuple[Callable[[Engine, datetime], None], str]] = {
    "missing key": (fail_for_want_of_a_key, "DATA_AWS_SECRET_ACCESS_KEY"),
    "database error": (fail_when_the_database_does, "IntegrityError"),
}
"""Each way an import fails as a whole, and what the reason it leaves must name."""

SECRETS = ("AKIADATALAYER", "s3cr3t")
"""What those failures handle and no output may show: the key that is set, a value written."""


def _import(engine: Engine, at: datetime, objects: FakeObjects | None) -> AttemptOutcome:
    return import_at_run_start(
        engine,
        reads=(),
        full_comparison_day=None,
        objects=objects,
        clock=lambda: at,
        sleep=pytest.fail,
    ).outcome
