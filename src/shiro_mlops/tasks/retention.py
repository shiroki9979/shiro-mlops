"""Retention of platform models (ADR-0020 §2.6): which stored ones are removed.

A stored platform model is removed when it is none of the task's serving model (newest
activation), platform model (``shiro_mlops.tasks.platform_model``) or pinned model
(``serving/<task_id>.toml``), and either

- it served, and stopped serving ``PLATFORM_MODEL_RETENTION`` (30 days) ago or longer,
  counted from the activation that replaced it; or
- it never served (no activation names it): it was replaced as the platform model
  before it served, for example after winning while something was pinned.

A platform model that never served goes as soon as a gate winner replaces it
(``ModelVersions.remove_replaced_platform_model``, called by platform training); the
daily cleanup (``ModelVersions.clean_platform_models``) removes the rest and any the
training run left behind. This module only decides, from one snapshot of the task's
model versions and its desired state; ``shiro_mlops.tasks.model_versions.ModelVersions``
is the entry and removes the directories.

Only directories are removed; activations, gate verdicts and servability reports stay.
Hand-off packages are never touched. A rollback to a removed model is rejected as
``reconcile-model-not-stored``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.tasks.serving_state import ServingState

if TYPE_CHECKING:
    from shiro_mlops.tasks.model_versions import TaskModelVersions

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


def expired_platform_models(
    versions: TaskModelVersions, desired: ServingState, *, now: datetime, retention: timedelta
) -> tuple[str, ...]:
    """The task's stored platform models that retention no longer keeps, sorted."""
    return tuple(
        sha256
        for sha256 in versions.stored_sha256s(Provenance.PLATFORM)
        if not _protected(versions, desired, sha256)
        and _expired(versions.history, sha256, now=now, retention=retention)
    )


def goes_when_replaced(versions: TaskModelVersions, desired: ServingState, sha256: str) -> bool:
    """Whether the replaced platform model ``sha256`` is removed at once: it never served and is not protected."""
    return not versions.served(sha256) and not _protected(versions, desired, sha256)


def _protected(versions: TaskModelVersions, desired: ServingState, sha256: str) -> bool:
    """Whether ``sha256`` is the platform model, the serving model or the pinned model."""
    return sha256 in (versions.platform_sha256, versions.serving_sha256, desired.pinned_model)


def _expired(
    history: tuple[RecordedActivation, ...], sha256: str, *, now: datetime, retention: timedelta
) -> bool:
    """Whether ``sha256`` never served, or stopped serving ``retention`` ago or longer."""
    stopped = _stopped_serving_at(history, sha256)
    return stopped is None or now - stopped >= retention


def _stopped_serving_at(history: tuple[RecordedActivation, ...], sha256: str) -> datetime | None:
    """When the activation after ``sha256``'s last one replaced it; ``None`` if it never served.

    Called only for a model that is not serving, so a later activation exists.
    """
    stopped = None
    for previous, following in zip(history, history[1:], strict=False):
        if previous.model_sha256 == sha256 and following.model_sha256 != sha256:
            stopped = following.activation.activated_at
    return stopped
