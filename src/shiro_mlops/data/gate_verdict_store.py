"""The owner of ``gate_verdict``: one row per evaluation gate verdict (ADR-0020 §2.3).

A verdict is keyed by the candidate's SHA-256, the opponent's SHA-256 (``None`` for the
output contract's naive baseline) and the scorer version. The rules that read these
rows (``failed`` is final, a ``passed`` holds only for its opponent and scorer
version) live in ``shiro_mlops.tasks.gate``. The table is append-only and the database
rejects UPDATE and DELETE (migration ``0010_create_gate_verdict``), so this store only
appends and reads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.activation_store import Provenance

_COLUMNS = (
    "task_id, candidate_sha256, candidate_provenance, opponent_sha256, verdict, "
    "scorer_version, core_metric, tolerance, candidate_core_metric, opponent_core_metric, "
    "naive_core_metric, window_start, window_end, report, evaluated_at"
)
_SHA256 = re.compile(r"[0-9a-f]{64}")


class Verdict(StrEnum):
    """The value of a gate verdict."""

    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class GateVerdict:
    """One gate verdict as it is written.

    ``tolerance`` is the relative margin a platform training result was allowed;
    ``None`` for a hand-off, which must score strictly better. The core metrics are
    ``None`` where the window could not support them. ``window_start`` and
    ``window_end`` are the first and last origin scored, ``None`` when none was.
    ``report`` holds the details: the reason, each side's admitted and rejected
    origins and diagnostic metrics. Times are Taiwan-local.
    """

    task_id: str
    candidate_sha256: str
    candidate_provenance: Provenance
    opponent_sha256: str | None
    verdict: Verdict
    scorer_version: int
    core_metric: str
    tolerance: float | None
    candidate_core_metric: float | None
    opponent_core_metric: float | None
    naive_core_metric: float | None
    window_start: datetime | None
    window_end: datetime | None
    report: Mapping[str, Any]
    evaluated_at: datetime

    def __post_init__(self) -> None:
        for name in ("candidate_sha256", "opponent_sha256"):
            value = getattr(self, name)
            if value is not None and not _SHA256.fullmatch(value):
                raise ValueError(f"{name} must be 64 lowercase hex characters, got {value!r}")


@dataclass(frozen=True)
class RecordedGateVerdict:
    """A gate verdict as stored: ``id`` orders rows and is what a ``gate`` activation refers to."""

    id: int
    verdict: GateVerdict


class GateVerdictStore:
    """Append and read gate verdicts."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def append(self, verdict: GateVerdict) -> RecordedGateVerdict:
        """Write one row; rows are never changed or removed afterwards."""
        with self._engine.begin() as connection:
            row_id = connection.execute(
                text(
                    f"INSERT INTO gate_verdict ({_COLUMNS}) VALUES (:task_id, :candidate_sha256, "
                    ":candidate_provenance, :opponent_sha256, :verdict, :scorer_version, "
                    ":core_metric, :tolerance, :candidate_core_metric, :opponent_core_metric, "
                    ":naive_core_metric, :window_start, :window_end, :report, :evaluated_at) "
                    "RETURNING id"
                ),
                {
                    "task_id": verdict.task_id,
                    "candidate_sha256": verdict.candidate_sha256,
                    "candidate_provenance": verdict.candidate_provenance.value,
                    "opponent_sha256": verdict.opponent_sha256,
                    "verdict": verdict.verdict.value,
                    "scorer_version": verdict.scorer_version,
                    "core_metric": verdict.core_metric,
                    "tolerance": verdict.tolerance,
                    "candidate_core_metric": verdict.candidate_core_metric,
                    "opponent_core_metric": verdict.opponent_core_metric,
                    "naive_core_metric": verdict.naive_core_metric,
                    "window_start": _storage_time(verdict.window_start),
                    "window_end": _storage_time(verdict.window_end),
                    "report": json.dumps(dict(verdict.report), ensure_ascii=False),
                    "evaluated_at": to_storage_time(verdict.evaluated_at),
                },
            ).scalar_one()
        return RecordedGateVerdict(id=int(row_id), verdict=verdict)

    def get(self, verdict_id: int) -> RecordedGateVerdict | None:
        """The verdict with this ``id``; ``None`` when there is none."""
        rows = self._select("id = :id", {"id": verdict_id})
        return rows[0] if rows else None

    def for_candidate(self, task_id: str, candidate_sha256: str) -> tuple[RecordedGateVerdict, ...]:
        """Every verdict on one candidate of the task, oldest first."""
        return self._select(
            "task_id = :task_id AND candidate_sha256 = :candidate_sha256",
            {"task_id": task_id, "candidate_sha256": candidate_sha256},
        )

    def history(self, task_id: str) -> tuple[RecordedGateVerdict, ...]:
        """Every verdict of the task, oldest first."""
        return self._select("task_id = :task_id", {"task_id": task_id})

    def _select(self, where: str, params: dict[str, Any]) -> tuple[RecordedGateVerdict, ...]:
        with self._engine.connect() as connection:
            rows = (
                connection.execute(
                    text(f"SELECT id, {_COLUMNS} FROM gate_verdict WHERE {where} ORDER BY id"),
                    params,
                )
                .mappings()
                .all()
            )
        return tuple(_from_row(row) for row in rows)


def _storage_time(value: datetime | None) -> datetime | None:
    return None if value is None else to_storage_time(value)


def _time(row: Any, column: str) -> datetime | None:
    value = row[column]
    return None if value is None else from_storage_time(value, column=f"gate_verdict.{column}")


def _float(value: Any) -> float | None:
    return None if value is None else float(value)


def _from_row(row: Any) -> RecordedGateVerdict:
    return RecordedGateVerdict(
        id=int(row["id"]),
        verdict=GateVerdict(
            task_id=row["task_id"],
            candidate_sha256=row["candidate_sha256"],
            candidate_provenance=Provenance(row["candidate_provenance"]),
            opponent_sha256=row["opponent_sha256"],
            verdict=Verdict(row["verdict"]),
            scorer_version=int(row["scorer_version"]),
            core_metric=row["core_metric"],
            tolerance=_float(row["tolerance"]),
            candidate_core_metric=_float(row["candidate_core_metric"]),
            opponent_core_metric=_float(row["opponent_core_metric"]),
            naive_core_metric=_float(row["naive_core_metric"]),
            window_start=_time(row, "window_start"),
            window_end=_time(row, "window_end"),
            report=json.loads(row["report"]),
            evaluated_at=from_storage_time(row["evaluated_at"], column="gate_verdict.evaluated_at"),
        ),
    )
