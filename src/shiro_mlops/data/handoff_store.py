"""The owner of ``model_handoff``: one row per ``submit`` of a hand-off package (ADR-0020 §2.1).

A row names the ML task, the SHA-256 of the package as copied into the hand-off store,
the research provenance it declares (source revision and data freeze) and whether the
source revision was an ancestor of the development branch when it was submitted. The
table is append-only and the database rejects UPDATE and DELETE (migration
``0011_create_model_handoff``), so this store only appends and reads.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time

_COLUMNS = (
    "task_id, model_sha256, source_revision, freeze_sha256, source_revision_on_dev, submitted_at"
)
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Handoff:
    """One submission as it is written; ``submitted_at`` is Taiwan-local."""

    task_id: str
    model_sha256: str
    source_revision: str
    freeze_sha256: str
    source_revision_on_dev: bool
    submitted_at: datetime

    def __post_init__(self) -> None:
        for name in ("model_sha256", "freeze_sha256"):
            value = getattr(self, name)
            if not _SHA256.fullmatch(value):
                raise ValueError(f"{name} must be 64 lowercase hex characters, got {value!r}")


@dataclass(frozen=True)
class RecordedHandoff:
    """A submission as stored; ``id`` orders the rows."""

    id: int
    handoff: Handoff


class HandoffStore:
    """Append and read submissions; ``clock`` stamps the ones ``record`` writes (Taiwan-local)."""

    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] = taiwan_now) -> None:
        self._engine = engine
        self._clock = clock

    def record(
        self,
        task_id: str,
        model_sha256: str,
        *,
        source_revision: str,
        freeze_sha256: str,
        source_revision_on_dev: bool,
    ) -> RecordedHandoff:
        """Append a submission made just now."""
        return self.append(
            Handoff(
                task_id=task_id,
                model_sha256=model_sha256,
                source_revision=source_revision,
                freeze_sha256=freeze_sha256,
                source_revision_on_dev=source_revision_on_dev,
                submitted_at=self._clock(),
            )
        )

    def append(self, handoff: Handoff) -> RecordedHandoff:
        """Write one row; rows are never changed or removed afterwards."""
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO model_handoff ({_COLUMNS}) VALUES (:task_id, :model_sha256, "
                    ":source_revision, :freeze_sha256, :source_revision_on_dev, :submitted_at) "
                    "RETURNING id"
                ),
                {
                    "task_id": handoff.task_id,
                    "model_sha256": handoff.model_sha256,
                    "source_revision": handoff.source_revision,
                    "freeze_sha256": handoff.freeze_sha256,
                    "source_revision_on_dev": handoff.source_revision_on_dev,
                    "submitted_at": to_storage_time(handoff.submitted_at),
                },
            ).scalar_one()
        return RecordedHandoff(id=int(row_id), handoff=handoff)

    def for_model(self, model_sha256: str) -> tuple[RecordedHandoff, ...]:
        """Every submission of one package, oldest first."""
        return self._select("model_sha256 = :sha256", {"sha256": model_sha256})

    def referencing_freeze(self, freeze_sha256: str) -> tuple[RecordedHandoff, ...]:
        """Every submission of a package trained on the freeze with this SHA-256, oldest first."""
        return self._select("freeze_sha256 = :sha256", {"sha256": freeze_sha256})

    def history(self) -> tuple[RecordedHandoff, ...]:
        """Every submission, oldest first."""
        return self._select("1 = 1", {})

    def _select(self, where: str, params: dict[str, Any]) -> tuple[RecordedHandoff, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(f"SELECT id, {_COLUMNS} FROM model_handoff WHERE {where} ORDER BY id"),
                    params,
                )
                .mappings()
                .all()
            )
        return tuple(_from_row(row) for row in rows)


def _from_row(row: Any) -> RecordedHandoff:
    return RecordedHandoff(
        id=int(row["id"]),
        handoff=Handoff(
            task_id=row["task_id"],
            model_sha256=row["model_sha256"],
            source_revision=row["source_revision"],
            freeze_sha256=row["freeze_sha256"],
            source_revision_on_dev=bool(row["source_revision_on_dev"]),
            submitted_at=from_storage_time(
                row["submitted_at"], column="model_handoff.submitted_at"
            ),
        ),
    )
