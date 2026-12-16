"""Retention of platform models (ADR-0020 §2.6): which stored ones are removed.

A stored platform model is removed when it is none of the task's serving model (newest
activation), platform model (``shiro_mlops.tasks.platform_model``) or pinned model
(``serving/<task_id>.toml``), and either

- it served, and stopped serving ``PLATFORM_MODEL_RETENTION`` (30 days) ago or longer,
  counted from the activation that replaced it; or
- it never served (no activation names it): it was replaced as the platform model
  before it served, for example after winning while something was pinned.

A platform model that never served goes as soon as a gate winner replaces it
(``remove_replaced_platform_model``, called by platform training); the daily cleanup
(``clean_platform_models``) removes the rest and any the training run left behind.

Only directories are removed; activations, gate verdicts and servability reports stay.
Hand-off packages are never touched. A rollback to a removed model is rejected as
``reconcile-model-not-stored``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from shiro_mlops.data.activation_store import RecordedActivation
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.tasks.model_store import ModelStore
from shiro_mlops.tasks.platform_model import platform_model_sha256
from shiro_mlops.tasks.serving_state import ServingState

# SYNC(docs/reference/ml-tasks.md): 保留天數寫在 ml-tasks.md 的平台模型保留一節
PLATFORM_MODEL_RETENTION = timedelta(days=30)


@dataclass(frozen=True)
class PlatformModelCleanup:
    """What one task's cleanup removed and kept, by SHA-256, both sorted."""

    task_id: str
    removed: tuple[str, ...]
    kept: tuple[str, ...]

    def summary(self) -> str:
        removed = ", ".join(self.removed) or "nothing"
        return f"{self.task_id}: removed {removed}; kept {len(self.kept)} platform model(s)"


@dataclass(frozen=True)
class TaskRetention:
    """One task's stored platform models and the records retention reads to decide which stay."""

    task_id: str
    models: ModelStore
    verdicts: GateVerdictStore
    desired: ServingState

    def records(self) -> RetentionRecords:
        """Read the task's activations once; the protected set is derived from that read."""
        history = self.models.activations.history(self.task_id)
        platform = platform_model_sha256(
            self.task_id, activations=self.models.activations, verdicts=self.verdicts
        )
        serving = history[-1].model_sha256 if history else None
        return RetentionRecords(history, frozenset({platform, serving, self.desired.pinned_model}))


@dataclass(frozen=True)
class RetentionRecords:
    """The activations as read once, and the SHA-256s never removed.

    ``protected`` holds the platform model, the serving model and the pinned model;
    ``None`` stands for any of them that does not exist.
    """

    history: tuple[RecordedActivation, ...]
    protected: frozenset[str | None]

    def served(self, sha256: str) -> bool:
        return any(recorded.model_sha256 == sha256 for recorded in self.history)


def clean_platform_models(
    task: TaskRetention, *, now: datetime, retention: timedelta = PLATFORM_MODEL_RETENTION
) -> PlatformModelCleanup:
    """Remove the task's stored platform models that retention no longer keeps."""
    # WHY-NOT(stored_sha256s): 先列出目錄再讀紀錄；訓練先寫判定才存放，因此讀紀錄時一定看得到列出的每一份的判定。
    stored = task.models.stored_sha256s(task.task_id)
    records = task.records()
    removed = []
    for sha256 in stored:
        if sha256 in records.protected:
            continue
        stopped = _stopped_serving_at(records.history, sha256)
        if stopped is not None and now - stopped < retention:
            continue
        task.models.remove(task.task_id, sha256)
        removed.append(sha256)
    kept = tuple(sha256 for sha256 in stored if sha256 not in removed)
    return PlatformModelCleanup(task.task_id, removed=tuple(removed), kept=kept)


def remove_replaced_platform_model(task: TaskRetention, replaced_sha256: str) -> bool:
    """Remove the platform model a gate winner replaced if it never served; return whether it was.

    Called after the winner's ``passed`` verdict is written and the winner is stored. A
    model with any activation served and waits for ``clean_platform_models``; one that
    is still the platform model, serving or pinned is kept.
    """
    records = task.records()
    if records.served(replaced_sha256) or replaced_sha256 in records.protected:
        return False
    task.models.remove(task.task_id, replaced_sha256)
    return True


def _stopped_serving_at(history: tuple[RecordedActivation, ...], sha256: str) -> datetime | None:
    """When the activation after ``sha256``'s last one replaced it; ``None`` if it never served.

    Called only for a model that is not serving, so a later activation exists.
    """
    stopped = None
    for previous, following in zip(history, history[1:], strict=False):
        if previous.model_sha256 == sha256 and following.model_sha256 != sha256:
            stopped = following.activation.activated_at
    return stopped
