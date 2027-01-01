"""Import states of a stack whose sources ended up in every way an import can leave them."""

from datetime import datetime

from sqlalchemy.engine import Engine

from shiro_mlops.raw_import.status import (
    ImportErrorKind,
    ImportProblem,
    ImportState,
    ImportStatus,
    record_status,
)
from tests.raw_import_objects import FORECAST_089, FORECAST_091, OBSERVATIONS, REGIONS, UNITS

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
