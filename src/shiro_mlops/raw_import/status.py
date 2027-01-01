"""Each source's import state (匯入狀態, ADR-0021 §2.4) and how the last import ended, kept between
imports.

A source that was never imported has no row, and reading says so instead of assuming a state.
An import that could not run leaves the states earlier ones left, so its end is kept beside them.
Reads touch only the database.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal

from sqlalchemy import RowMapping, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from shiro_mlops.core.storage_time import (
    from_storage_time,
    from_storage_time_or_none,
    to_storage_time,
    to_storage_time_or_none,
)
from shiro_mlops.raw_import.ledger import watermarks
from shiro_mlops.raw_responses.sources import load_sources

logger = logging.getLogger(__name__)

STATUS_TABLE = "raw_import_status"
LAST_OUTCOME_TABLE = "raw_import_last_outcome"


class ImportState(StrEnum):
    """How the last import that reached a source left it.

    ``VERIFIED``: every key it listed is in the ledger and the last full comparison passed.
    ``UNREACHABLE``: the objects could not be listed or read, or it ran offline.
    ``INCONSISTENT``: a listed key is not in the ledger, or differs from it. That covers an object
    that could not be stored, and a source whose turn the time limit cut short, even before it
    was listed.
    """

    VERIFIED = "verified"
    UNREACHABLE = "unreachable"
    INCONSISTENT = "inconsistent"


NEVER_IMPORTED: Final = "never_imported"
ReportedImportState = ImportState | Literal["never_imported"]
"""What a source's state reads as to anyone outside the import: one with no record is named too."""


class AttemptOutcome(StrEnum):
    """How one import ended. Only ``COMPLETED`` judged every source.

    Without the lock it changed no state; one that failed left the sources it did not get to.
    """

    COMPLETED = "completed"
    LOCK_NOT_ACQUIRED = "lock_not_acquired"
    FAILED = "failed"


KeptOutcome = Literal[AttemptOutcome.COMPLETED, AttemptOutcome.FAILED]
"""The outcomes the database keeps: an import without the lock leaves the record to its holder."""


@dataclass(frozen=True)
class LastImport:
    """How the last import that got to run, or failed to, ended; ``ended_at`` is Taiwan-local.

    ``error`` is set exactly when it failed, and holds no key or password.
    """

    outcome: KeptOutcome
    ended_at: datetime
    error: str | None


class ImportErrorKind(StrEnum):
    """Why a source was not verified. The first three leave it unreachable, the rest inconsistent.

    ``TIME_LIMIT``: the limit passed before the source was done, or before it was even listed.
    ``WRITE_FAILED``: an object's rows could not be written to the database, or the object could
    not be kept in the mirror; the source stopped there and the message names the object.
    """

    LISTING_FAILED = "listing_failed"
    READ_FAILED = "read_failed"
    OFFLINE = "offline"
    TIME_LIMIT = "time_limit"
    WRITE_FAILED = "write_failed"
    OBJECT_CHANGED = "object_changed"
    FULL_COMPARISON_NOT_PASSED = "full_comparison_not_passed"


@dataclass(frozen=True)
class ImportProblem:
    """The most recent reason a source was not verified; ``message`` holds no key or password."""

    at: datetime
    kind: ImportErrorKind
    message: str


@dataclass(frozen=True)
class ImportStatus:
    """A source's persisted state; instants are Taiwan-local.

    ``last_error`` stays after a later import verifies the source, as ``last_verified_at`` stays
    after a later one does not. ``last_full_comparison_passed`` is ``None`` until a full listing
    has completed, and ``False`` again once an offline import recorded an object, or left out a
    damaged copy: the mirror may lack others, which only a full comparison finds.
    ``unparseable_count`` counts every unparseable object in the ledger.
    """

    state: ImportState
    last_verified_at: datetime | None
    last_full_comparison_at: datetime | None
    last_full_comparison_passed: bool | None
    last_error: ImportProblem | None
    unparseable_count: int


@dataclass(frozen=True)
class SourceImportRecord:
    """What the database knows of one source's imports.

    ``status`` is ``None`` when no import of it was ever recorded. ``watermark`` (匯入水位) is
    the latest fetch time in the ledger, ``None`` when the ledger holds none.
    """

    source_id: str
    status: ImportStatus | None
    watermark: datetime | None

    @property
    def state(self) -> ReportedImportState:
        """The state the last import left it in, or ``never_imported``."""
        return NEVER_IMPORTED if self.status is None else self.status.state


def read_import_records(engine: Engine) -> dict[str, SourceImportRecord]:
    """Every source of the source list, in its order, with its state and watermark."""
    with engine.connect() as conn:
        return import_records(conn)


def import_records(conn: Connection) -> dict[str, SourceImportRecord]:
    """``read_import_records`` inside the caller's transaction."""
    statuses = {
        row["source_id"]: _status(row)
        for row in conn.execute(text(f"SELECT * FROM {STATUS_TABLE}")).mappings()
    }
    latest = watermarks(conn)
    return {
        source_id: SourceImportRecord(source_id, statuses.get(source_id), latest.get(source_id))
        for source_id in load_sources()
    }


def import_status_payload(records: Mapping[str, SourceImportRecord]) -> list[dict[str, Any]]:
    """The records as JSON, one object per source in order.

    Times are Taiwan-local ISO strings without an offset, as in the rest of a monitoring report.
    ``last_error_kind`` may be of an earlier import than the one that verified the source.
    """
    return [_payload(record) for record in records.values()]


def _payload(record: SourceImportRecord) -> dict[str, Any]:
    status = record.status
    verified_at = None if status is None else status.last_verified_at
    error = None if status is None else status.last_error
    return {
        "source_id": record.source_id,
        "state": str(record.state),
        "last_verified_at": None if verified_at is None else verified_at.isoformat(),
        "last_error_kind": None if error is None else error.kind.value,
        "unparseable_count": 0 if status is None else status.unparseable_count,
    }


_COLUMNS = (
    "source_id",
    "state",
    "last_verified_at",
    "last_full_comparison_at",
    "last_full_comparison_passed",
    "last_error_at",
    "last_error_kind",
    "last_error_message",
    "unparseable_count",
)


def record_status(conn: Connection, source_id: str, status: ImportStatus) -> None:
    """Replace the source's state."""
    error = status.last_error
    conn.execute(
        text(
            f"INSERT INTO {STATUS_TABLE} ({', '.join(_COLUMNS)}) "
            f"VALUES ({', '.join(f':{column}' for column in _COLUMNS)}) "
            "ON CONFLICT (source_id) DO UPDATE SET "
            + ", ".join(f"{column} = EXCLUDED.{column}" for column in _COLUMNS[1:])
        ),
        {
            "source_id": source_id,
            "state": status.state.value,
            "last_verified_at": to_storage_time_or_none(status.last_verified_at),
            "last_full_comparison_at": to_storage_time_or_none(status.last_full_comparison_at),
            "last_full_comparison_passed": status.last_full_comparison_passed,
            "last_error_at": None if error is None else to_storage_time_or_none(error.at),
            "last_error_kind": None if error is None else error.kind.value,
            "last_error_message": None if error is None else error.message,
            "unparseable_count": status.unparseable_count,
        },
    )


def _status(row: RowMapping) -> ImportStatus:
    passed = row["last_full_comparison_passed"]
    error_at = from_storage_time_or_none(row["last_error_at"])
    return ImportStatus(
        state=ImportState(row["state"]),
        last_verified_at=from_storage_time_or_none(row["last_verified_at"]),
        last_full_comparison_at=from_storage_time_or_none(row["last_full_comparison_at"]),
        last_full_comparison_passed=None if passed is None else bool(passed),
        last_error=None
        if error_at is None
        else ImportProblem(
            error_at, ImportErrorKind(row["last_error_kind"]), row["last_error_message"]
        ),
        unparseable_count=int(row["unparseable_count"]),
    )


def read_last_import(engine: Engine) -> LastImport | None:
    """How the last import into this database ended, or ``None`` when none was recorded."""
    with engine.connect() as conn:
        row = conn.execute(text(f"SELECT * FROM {LAST_OUTCOME_TABLE}")).mappings().one_or_none()
    if row is None:
        return None
    completed = row["outcome"] == AttemptOutcome.COMPLETED
    return LastImport(
        outcome=AttemptOutcome.COMPLETED if completed else AttemptOutcome.FAILED,
        ended_at=from_storage_time(row["ended_at"], column="ended_at"),
        error=row["error"],
    )


def failure_reason(error: Exception) -> str:
    """What may be kept and shown of what failed an import: a database error's kind alone, as its
    text can quote the values and the connection it was given."""
    return type(error).__name__ if isinstance(error, SQLAlchemyError) else str(error)


def keep_last_import(engine: Engine, last: LastImport) -> None:
    """Replace the record of the last import; a database that refuses it is only logged.

    What failed the import may well fail this too, and the import's own result must still reach
    its caller.
    """
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"INSERT INTO {LAST_OUTCOME_TABLE} (id, outcome, ended_at, error) "
                    "VALUES (1, :outcome, :ended_at, :error) "
                    "ON CONFLICT (id) DO UPDATE SET outcome = EXCLUDED.outcome, "
                    "ended_at = EXCLUDED.ended_at, error = EXCLUDED.error"
                ),
                {
                    "outcome": last.outcome.value,
                    "ended_at": to_storage_time(last.ended_at),
                    "error": last.error,
                },
            )
    except SQLAlchemyError as error:
        logger.warning("Cannot record how the import ended: %s", type(error).__name__)
