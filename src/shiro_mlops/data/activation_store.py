"""The owner of ``activation``: one row each time a task's serving model changes.

The newest row of a task names the model the API serves and issued forecasts use
(ADR-0020 §2.4); the model store finds that model's directory by the row's SHA-256
(``shiro_mlops.tasks.model_store.ModelStore``). The table is append-only and the
database rejects UPDATE and DELETE (migration ``0008_create_activation``), so this store
only appends and reads.

Rows are written by the reconciler (``shiro_mlops.tasks.reconciler``) once a desired
model is verified, and once per task by the adoption of a model of the earlier layout.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time, to_storage_time

_COLUMNS = (
    "task_id, model_sha256, provenance, basis, basis_record_id, platform_commit, activated_at"
)
_SHA256 = re.compile(r"[0-9a-f]{64}")


class Provenance(StrEnum):
    """Where a model version came from: platform training or a researcher's handoff package."""

    PLATFORM = "platform"
    HANDOFF = "handoff"


class ActivationBasis(StrEnum):
    """Why a model version became the serving model.

    ``gate`` refers to a ``passed`` gate verdict; ``rollback`` refers to the earlier
    activation of the same SHA-256; ``grandfathered`` refers to nothing.
    """

    GATE = "gate"
    ROLLBACK = "rollback"
    GRANDFATHERED = "grandfathered"


@dataclass(frozen=True)
class Activation:
    """One change of a task's serving model, as it is written.

    ``basis_record_id`` is the ``id`` of the record the basis refers to: a gate verdict
    for ``gate``, an earlier ``activation`` row for ``rollback``, ``None`` for
    ``grandfathered``. ``platform_commit`` is the commit the host ran, from
    ``WorktreeUpdateStore.latest_commit()``; ``None`` before the first worktree update.
    ``activated_at`` is Taiwan-local.
    """

    task_id: str
    model_sha256: str
    provenance: Provenance
    basis: ActivationBasis
    basis_record_id: int | None
    platform_commit: str | None
    activated_at: datetime

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.model_sha256):
            raise ValueError(
                f"model_sha256 must be 64 lowercase hex characters, got {self.model_sha256!r}"
            )
        refers = self.basis is not ActivationBasis.GRANDFATHERED
        if refers != (self.basis_record_id is not None):
            raise ValueError(
                f"basis {self.basis.value!r} "
                + ("needs" if refers else "takes no")
                + " basis_record_id"
            )
        if (
            self.basis is ActivationBasis.GRANDFATHERED
            and self.provenance is not Provenance.PLATFORM
        ):
            raise ValueError("Only platform models are grandfathered")


@dataclass(frozen=True)
class RecordedActivation:
    """An activation as stored: ``id`` orders rows and is what a rollback refers to."""

    id: int
    activation: Activation

    @property
    def model_sha256(self) -> str:
        return self.activation.model_sha256


class ActivationStore:
    """Append and read activations."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def append(self, activation: Activation) -> RecordedActivation:
        """Write one row; rows are never changed or removed afterwards."""
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO activation ({_COLUMNS}) VALUES (:task_id, :model_sha256, "
                    ":provenance, :basis, :basis_record_id, :platform_commit, :activated_at) "
                    "RETURNING id"
                ),
                {
                    "task_id": activation.task_id,
                    "model_sha256": activation.model_sha256,
                    "provenance": activation.provenance.value,
                    "basis": activation.basis.value,
                    "basis_record_id": activation.basis_record_id,
                    "platform_commit": activation.platform_commit,
                    "activated_at": to_storage_time(activation.activated_at),
                },
            ).scalar_one()
        return RecordedActivation(id=int(row_id), activation=activation)

    def latest(self, task_id: str) -> RecordedActivation | None:
        """The task's newest activation, naming its serving model; ``None`` before any."""
        rows = self._select(task_id, "ORDER BY id DESC LIMIT 1")
        return rows[0] if rows else None

    def history(self, task_id: str) -> tuple[RecordedActivation, ...]:
        """Every activation of the task, oldest first."""
        return self._select(task_id, "ORDER BY id")

    def _select(self, task_id: str, order: str) -> tuple[RecordedActivation, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(f"SELECT id, {_COLUMNS} FROM activation WHERE task_id = :task_id {order}"),
                    {"task_id": task_id},
                )
                .mappings()
                .all()
            )
        return tuple(_from_row(row) for row in rows)


def _from_row(row: Any) -> RecordedActivation:
    return RecordedActivation(
        id=int(row["id"]),
        activation=Activation(
            task_id=row["task_id"],
            model_sha256=row["model_sha256"],
            provenance=Provenance(row["provenance"]),
            basis=ActivationBasis(row["basis"]),
            basis_record_id=row["basis_record_id"],
            platform_commit=row["platform_commit"],
            activated_at=from_storage_time(row["activated_at"], column="activation.activated_at"),
        ),
    )
