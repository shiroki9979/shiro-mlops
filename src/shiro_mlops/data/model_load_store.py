"""The owner of ``model_load``: one row per attempt of the API to load an activated model.

The API writes a row each time it tries to load the model a task's newest activation
names, at startup and on a hot swap, whether the attempt loaded the model or failed
(ADR-0020 §5, 2026-11-30 note). A failure repeated with the same reason is not
written again. The table is append-only and the database rejects UPDATE and DELETE
(migration ``0011_create_model_load``), so this store only appends and reads.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time

_COLUMNS = "task_id, model_sha256, activation_id, outcome, reason, attempted_at"
_SHA256 = re.compile(r"[0-9a-f]{64}")


class LoadOutcome(StrEnum):
    """Whether the attempt left the model serving in the API."""

    LOADED = "loaded"
    FAILED = "failed"


@dataclass(frozen=True)
class ModelLoad:
    """One load attempt as it is written.

    ``activation_id`` is the ``activation`` row whose model was loaded; ``reason`` is
    set exactly when the attempt failed. ``attempted_at`` is Taiwan-local.
    """

    task_id: str
    model_sha256: str
    activation_id: int
    outcome: LoadOutcome
    reason: str | None
    attempted_at: datetime

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.model_sha256):
            raise ValueError(
                f"model_sha256 must be 64 lowercase hex characters, got {self.model_sha256!r}"
            )
        if (self.outcome is LoadOutcome.FAILED) != (self.reason is not None):
            raise ValueError("A load has a reason exactly when it failed")


@dataclass(frozen=True)
class RecordedModelLoad:
    """A load attempt as stored; ``id`` orders the rows."""

    id: int
    load: ModelLoad


class ModelLoadStore:
    """Append and read load attempts; ``clock`` stamps the attempts ``record`` writes (Taiwan-local)."""

    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] = taiwan_now) -> None:
        self._engine = engine
        self._clock = clock

    def record(
        self, task_id: str, model_sha256: str, *, activation_id: int, reason: str | None
    ) -> RecordedModelLoad:
        """Append an attempt made just now; it failed exactly when ``reason`` is given."""
        return self.append(
            ModelLoad(
                task_id=task_id,
                model_sha256=model_sha256,
                activation_id=activation_id,
                outcome=LoadOutcome.LOADED if reason is None else LoadOutcome.FAILED,
                reason=reason,
                attempted_at=self._clock(),
            )
        )

    def append(self, load: ModelLoad) -> RecordedModelLoad:
        """Write one row; rows are never changed or removed afterwards."""
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO model_load ({_COLUMNS}) VALUES (:task_id, :model_sha256, "
                    ":activation_id, :outcome, :reason, :attempted_at) RETURNING id"
                ),
                {
                    "task_id": load.task_id,
                    "model_sha256": load.model_sha256,
                    "activation_id": load.activation_id,
                    "outcome": load.outcome.value,
                    "reason": load.reason,
                    "attempted_at": to_storage_time(load.attempted_at),
                },
            ).scalar_one()
        return RecordedModelLoad(id=int(row_id), load=load)

    def latest(self, task_id: str) -> RecordedModelLoad | None:
        """The task's newest load attempt; ``None`` before any."""
        rows = self._select(task_id, "ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None

    def history(self, task_id: str) -> tuple[RecordedModelLoad, ...]:
        """Every load attempt of the task, oldest first."""
        return self._select(task_id, "ORDER BY id")

    def _select(self, task_id: str, order: str) -> tuple[RecordedModelLoad, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(f"SELECT id, {_COLUMNS} FROM model_load WHERE task_id = :task_id {order}"),
                    {"task_id": task_id},
                )
                .mappings()
                .all()
            )
        return tuple(_from_row(row) for row in rows)


def _from_row(row: Any) -> RecordedModelLoad:
    return RecordedModelLoad(
        id=int(row["id"]),
        load=ModelLoad(
            task_id=row["task_id"],
            model_sha256=row["model_sha256"],
            activation_id=int(row["activation_id"]),
            outcome=LoadOutcome(row["outcome"]),
            reason=row["reason"],
            attempted_at=from_storage_time(row["attempted_at"], column="model_load.attempted_at"),
        ),
    )
