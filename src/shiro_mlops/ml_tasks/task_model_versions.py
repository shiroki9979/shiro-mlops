"""One ML task's model versions as of one read: the snapshot ``ModelVersions`` takes and its rules judge.

- The serving model (現役模型) is the one the newest activation names.
- The platform model (平台模型) is derived by ``shiro_mlops.ml_tasks.platform_model``.
- Having served is a matter of records alone (ADR-0020 §2.5): any activation names the
  model. Whether its files are still stored is a separate answer; the models a task can
  be rolled back to are those for which both hold.

It reads nothing itself. ``shiro_mlops.ml_tasks.model_versions.ModelVersions.snapshot``
builds it; ``shiro_mlops.ml_tasks.reconciler`` and ``shiro_mlops.ml_tasks.retention`` decide
from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar, cast

from shiro_mlops.data.activation_store import ActivationStore, Provenance, RecordedActivation
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict
from shiro_mlops.ml_tasks.platform_model import PlatformModel, platform_model

_RecordT = TypeVar("_RecordT")


@dataclass(frozen=True)
class _AlreadyRead(Generic[_RecordT]):
    """One task's records as read, answering ``history`` in place of the store they came from."""

    records: tuple[_RecordT, ...]

    def history(self, task_id: str) -> tuple[_RecordT, ...]:
        return self.records


@dataclass(frozen=True)
class TaskModelVersions:
    """One task's model versions as of one read; the answers derive from the fields alone.

    ``history`` and ``verdicts`` are the task's activations and gate verdicts, oldest
    first. ``stored`` names each stored directory by its provenance and SHA-256.
    """

    task_id: str
    history: tuple[RecordedActivation, ...]
    verdicts: tuple[RecordedGateVerdict, ...]
    stored: frozenset[tuple[Provenance, str]]

    @property
    def serving(self) -> RecordedActivation | None:
        """The newest activation: the serving model's SHA-256, provenance and record; ``None`` before any."""
        return self.history[-1] if self.history else None

    @property
    def serving_sha256(self) -> str | None:
        serving = self.serving
        return None if serving is None else serving.model_sha256

    @property
    def serving_is_stored(self) -> bool:
        """Whether the serving model's directory is in the store of its provenance; ``False`` before any activation."""
        serving = self.serving
        return serving is not None and self.is_stored(
            serving.model_sha256, serving.activation.provenance
        )

    @property
    def platform(self) -> PlatformModel | None:
        """The platform model and the record that made it one; ``None`` before it has one (cold start)."""
        # WHY-NOT(cast): platform_model asks its stores only for ``history``; handing it the records
        # already read keeps this answer from the same read as the others, without a second query.
        return platform_model(
            self.task_id,
            activations=cast(ActivationStore, _AlreadyRead(self.history)),
            verdicts=cast(GateVerdictStore, _AlreadyRead(self.verdicts)),
        )

    @property
    def platform_sha256(self) -> str | None:
        platform = self.platform
        return None if platform is None else platform.sha256

    def latest_activation(self, sha256: str) -> RecordedActivation | None:
        """The newest activation of ``sha256``: what a rollback to it refers to; ``None`` if it never served."""
        for recorded in reversed(self.history):
            if recorded.model_sha256 == sha256:
                return recorded
        return None

    def served(self, sha256: str) -> bool:
        """Whether any activation names ``sha256``, stored or not."""
        return self.latest_activation(sha256) is not None

    def is_stored(self, sha256: str, provenance: Provenance) -> bool:
        """Whether the directory of ``sha256`` is in the store of its provenance; its hash is not checked."""
        return (provenance, sha256) in self.stored

    def stored_sha256s(self, provenance: Provenance) -> tuple[str, ...]:
        """The SHA-256s stored under one provenance, sorted."""
        return tuple(sorted(sha256 for stored_as, sha256 in self.stored if stored_as is provenance))

    @property
    def rollback_sha256s(self) -> tuple[str, ...]:
        """Every SHA-256 that served and is still stored, first activation first, the serving model included."""
        return tuple(
            dict.fromkeys(
                recorded.model_sha256
                for recorded in self.history
                if self.is_stored(recorded.model_sha256, recorded.activation.provenance)
            )
        )
