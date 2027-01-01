"""The owner of ``worktree_update``: one row per run of the host update command.

The newest row is the authority on which commit the host's deployment checkout runs
(ADR-0020 §2.8); platform provenance takes its commit from ``latest_commit``, not from
the revision baked into an image. The table is append-only and the database rejects
UPDATE and DELETE (migration ``0007_create_worktree_update``), so this store only appends
and reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.append_only_table import AppendOnlyTable

_TABLE = "worktree_update"
_COLUMNS = (
    "updated_at",
    "from_commit",
    "to_commit",
    "target_commit",
    "method",
    "outcome",
    "forced",
    "detail",
)


class UpdateMethod(StrEnum):
    """How a run moved the worktree: without stopping anything, or through a full restart."""

    SERVING_ONLY = "serving_only"
    FULL = "full"


class UpdateOutcome(StrEnum):
    """How a run ended. ``aborted`` and ``up_to_date`` leave the worktree where it was.

    ``failed`` means the worktree is on the target but the services did not come back or
    the smoke check failed; the command never moves it back by itself.
    """

    SUCCEEDED = "succeeded"
    UP_TO_DATE = "up_to_date"
    ABORTED = "aborted"
    FAILED = "failed"


@dataclass(frozen=True)
class WorktreeUpdate:
    """One run of the host update command.

    ``to_commit`` is HEAD when the run ended, whatever the outcome; ``target_commit`` is
    the commit the run tried to reach, ``None`` when it never resolved one. ``method`` is
    ``None`` when the run stopped before choosing one. ``updated_at`` is Taiwan-local.
    """

    from_commit: str
    to_commit: str
    target_commit: str | None
    method: UpdateMethod | None
    outcome: UpdateOutcome
    forced: bool
    detail: str
    updated_at: datetime


class WorktreeUpdateStore:
    """Append and read worktree update records."""

    def __init__(self, engine: Engine) -> None:
        self._table = AppendOnlyTable(engine, _TABLE, _COLUMNS, _from_row)
        self._ids = AppendOnlyTable(engine, _TABLE, _COLUMNS, _row_id)

    def append(self, update: WorktreeUpdate) -> None:
        """Write one record; records are never changed or removed afterwards."""
        self._table.insert(
            {
                "updated_at": to_storage_time(update.updated_at),
                "from_commit": update.from_commit,
                "to_commit": update.to_commit,
                "target_commit": update.target_commit,
                "method": None if update.method is None else update.method.value,
                "outcome": update.outcome.value,
                "forced": update.forced,
                "detail": update.detail,
            }
        )

    def latest(self) -> WorktreeUpdate | None:
        """Return the newest record, or ``None`` before the command has ever run."""
        return self._table.newest()

    def latest_commit(self) -> str | None:
        """Return the commit the host runs: ``to_commit`` of the newest record."""
        latest = self.latest()
        return None if latest is None else latest.to_commit

    def has_unresolved_failure(self) -> bool:
        """True when no ``full`` run has succeeded since the newest ``failed`` record.

        Only a full run restarts and checks the services, so no other record shows that
        they work again.
        """
        failed = self._ids.newest(outcome=UpdateOutcome.FAILED.value)
        if failed is None:
            return False
        repaired = self._ids.newest(
            outcome=UpdateOutcome.SUCCEEDED.value, method=UpdateMethod.FULL.value
        )
        return repaired is None or repaired < failed


def _row_id(row: Any) -> int:
    return int(row["id"])


def _from_row(row: Any) -> WorktreeUpdate:
    return WorktreeUpdate(
        from_commit=row["from_commit"],
        to_commit=row["to_commit"],
        target_commit=row["target_commit"],
        method=None if row["method"] is None else UpdateMethod(row["method"]),
        outcome=UpdateOutcome(row["outcome"]),
        forced=bool(row["forced"]),
        detail=row["detail"],
        updated_at=from_storage_time(row["updated_at"], column="worktree_update.updated_at"),
    )
