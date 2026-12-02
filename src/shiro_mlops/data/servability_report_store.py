"""The owner of ``servability_report``: one row per servability check the platform ran.

Only the platform's checks count (ADR-0020 §2.4); research's pre-check writes nothing.
The table is append-only and the database rejects UPDATE and DELETE (migration
``0009_create_servability_report``), so this store only appends and reads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.activation_store import Provenance

_COLUMNS = (
    "task_id, model_sha256, provenance, servable, stage, violations, platform_commit, checked_at"
)
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ServabilityCheck:
    """One servability check as it is written.

    ``stage`` is the last stage the check ran; ``violations`` holds one mapping per
    broken rule with ``rule``, ``path`` and ``message``. ``platform_commit`` is the
    commit the host ran, ``None`` when no worktree update was recorded. ``checked_at``
    is Taiwan-local.
    """

    task_id: str
    model_sha256: str
    provenance: Provenance
    servable: bool
    stage: str
    violations: tuple[Mapping[str, str], ...]
    platform_commit: str | None
    checked_at: datetime

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.model_sha256):
            raise ValueError(
                f"model_sha256 must be 64 lowercase hex characters, got {self.model_sha256!r}"
            )
        if self.servable == bool(self.violations):
            raise ValueError("A check is servable exactly when it found no violations")


@dataclass(frozen=True)
class RecordedServabilityCheck:
    """A servability check as stored; ``id`` orders the rows."""

    id: int
    check: ServabilityCheck


class ServabilityReportStore:
    """Append and read servability reports; ``clock`` stamps the checks ``record`` writes (Taiwan-local)."""

    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] = taiwan_now) -> None:
        self._engine = engine
        self._clock = clock

    def record(
        self,
        task_id: str,
        model_sha256: str,
        *,
        provenance: Provenance,
        stage: str,
        violations: tuple[Mapping[str, str], ...],
        platform_commit: str | None,
    ) -> RecordedServabilityCheck:
        """Append a check that ran just now; it is servable exactly when ``violations`` is empty."""
        return self.append(
            ServabilityCheck(
                task_id=task_id,
                model_sha256=model_sha256,
                provenance=provenance,
                servable=not violations,
                stage=stage,
                violations=violations,
                platform_commit=platform_commit,
                checked_at=self._clock(),
            )
        )

    def append(self, check: ServabilityCheck) -> RecordedServabilityCheck:
        """Write one row; rows are never changed or removed afterwards."""
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO servability_report ({_COLUMNS}) VALUES (:task_id, "
                    ":model_sha256, :provenance, :servable, :stage, :violations, "
                    ":platform_commit, :checked_at) RETURNING id"
                ),
                {
                    "task_id": check.task_id,
                    "model_sha256": check.model_sha256,
                    "provenance": check.provenance.value,
                    "servable": check.servable,
                    "stage": check.stage,
                    "violations": json.dumps(
                        [dict(violation) for violation in check.violations], ensure_ascii=False
                    ),
                    "platform_commit": check.platform_commit,
                    "checked_at": to_storage_time(check.checked_at),
                },
            ).scalar_one()
        return RecordedServabilityCheck(id=int(row_id), check=check)

    def for_model(self, task_id: str, model_sha256: str) -> tuple[RecordedServabilityCheck, ...]:
        """Every check of one artifact of the task, oldest first."""
        return self._select(
            "task_id = :task_id AND model_sha256 = :model_sha256",
            {"task_id": task_id, "model_sha256": model_sha256},
        )

    def history(self, task_id: str) -> tuple[RecordedServabilityCheck, ...]:
        """Every check of the task's artifacts, oldest first."""
        return self._select("task_id = :task_id", {"task_id": task_id})

    def _select(
        self, condition: str, parameters: Mapping[str, str]
    ) -> tuple[RecordedServabilityCheck, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(
                        f"SELECT id, {_COLUMNS} FROM servability_report "
                        f"WHERE {condition} ORDER BY id"
                    ),
                    parameters,
                )
                .mappings()
                .all()
            )
        return tuple(_from_row(row) for row in rows)


def _from_row(row: Any) -> RecordedServabilityCheck:
    return RecordedServabilityCheck(
        id=int(row["id"]),
        check=ServabilityCheck(
            task_id=row["task_id"],
            model_sha256=row["model_sha256"],
            provenance=Provenance(row["provenance"]),
            servable=bool(row["servable"]),
            stage=row["stage"],
            violations=tuple(json.loads(row["violations"])),
            platform_commit=row["platform_commit"],
            checked_at=from_storage_time(row["checked_at"], column="servability_report.checked_at"),
        ),
    )
