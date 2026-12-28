"""Every model version of an ML task: which one serves, which is the platform model, which served and which are stored.

``ModelVersions.snapshot`` reads one task's stored directories, activations and gate
verdicts once and returns a ``TaskModelVersions``, whose answers all come from that
read. A caller that wants newer answers takes another snapshot.

- The serving model (現役模型) is the one the newest activation names.
- The platform model (平台模型) is derived by ``shiro_mlops.tasks.platform_model``.
- Having served is a matter of records alone (ADR-0020 §2.5): any activation names the
  model. Whether its files are still stored is a separate answer; the models a task can
  be rolled back to are those for which both hold.

``ModelVersions.plan`` and ``ModelVersions.reconcile`` compare a task's desired state
(``shiro_mlops.tasks.serving_state``) with one snapshot by the rules of
``shiro_mlops.tasks.reconciler``. Only they and ``desired_state`` read the desired-state
files, so a file that cannot be read leaves every other answer available; it always
raises ``ServingStateError``, and a caller that tolerates it catches that itself.

A model is loaded here and nowhere else in the platform, named by what it is: the serving
model, the platform model (both of one snapshot) or a hand-off package. Every load has
the same strength (ADR-0020 §2.7): the directory is stored, hashes to its name and passes
the servability check of the platform as it is now, and only then is it loaded. The check
of a load writes no ``servability_report`` and does not judge the ancestry rule
(``source_revision_on_dev``); only a hand-off's recorded check does.

Dagster, the API, the smoke check and the hand-off CLI each open their ``ModelVersions``
with ``open_model_versions`` and their own paths. Opening adopts nothing: moving a model
of the earlier layout (``ModelVersions.adopt_existing``) is a separate step only the
Dagster entry points take.

Every write is an operation here too: storing a platform training result or a hand-off
package, deleting a package, removing the platform models retention no longer keeps
(rules in ``shiro_mlops.tasks.retention``), adoption, and the activations, which only
``reconcile`` and ``adopt_existing`` write. The files are handled by
``shiro_mlops.tasks.model_store.ModelStore``, which no caller sees; a path a person needs
to read is part of an answer (``SavedModel.directory``, ``platform_models_directory``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Generic, TypeVar, cast

from sqlalchemy.engine import Engine

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.tasks.artifact import DeclaredModel, read_artifact
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.model_store import LoadedModel, ModelStore, SavedModel
from shiro_mlops.tasks.platform_model import PlatformModel, platform_model
from shiro_mlops.tasks.reconciler import Reconciler, Reconciliation
from shiro_mlops.tasks.retention import (
    PLATFORM_MODEL_RETENTION,
    PlatformModelCleanup,
    expired_platform_models,
    goes_when_replaced,
)
from shiro_mlops.tasks.servability import ServabilityReport, check_servability
from shiro_mlops.tasks.serving_state import ServingState, load_serving_state

_RecordT = TypeVar("_RecordT")


class ModelNotServableError(ValueError):
    """The stored model fails the servability check, so it is not loaded; ``report`` is that check's."""

    def __init__(self, task_id: str, sha256: str, report: ServabilityReport) -> None:
        super().__init__(f"model {sha256} of {task_id} is {report.to_text()}")
        self.report = report


class ServedHandoffError(ValueError):
    """The hand-off package served its task, so it is never deleted."""


@dataclass(frozen=True)
class LoadedServingModel(LoadedModel):
    """The loaded serving model and the activation that names it."""

    activation: RecordedActivation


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


class ModelVersions:
    """The entry to every task's model versions; open it with ``open_model_versions``.

    ``serving_dir`` holds the desired-state files; no snapshot reads them. ``clock`` stamps
    the activations written here (Taiwan-local).
    """

    def __init__(
        self,
        store: ModelStore,
        activations: ActivationStore,
        verdicts: GateVerdictStore,
        worktree_updates: WorktreeUpdateStore,
        *,
        serving_dir: Path,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        self._store = store
        self._activations = activations
        self._serving_dir = serving_dir
        self._clock = clock
        self._verdicts = verdicts
        self._reconciler = Reconciler(store.directory, self._activate, worktree_updates)

    def snapshot(self, task_id: str) -> TaskModelVersions:
        """Read the task's stored directories, activations and gate verdicts, each once."""
        # WHY-NOT(stored): 先列出目錄再讀紀錄；訓練先寫判定才存放，因此讀紀錄時一定看得到列出的每一份的判定。
        # 反過來讀，保留清理會把剛存放的平台模型當成從未服務過的舊模型刪掉。
        stored = frozenset(
            (provenance, sha256)
            for provenance in Provenance
            for sha256 in self._store.stored_sha256s(task_id, provenance)
        )
        return TaskModelVersions(
            task_id,
            history=self._activations.history(task_id),
            verdicts=self._verdicts.history(task_id),
            stored=stored,
        )

    def serving_activation(self, task_id: str) -> RecordedActivation | None:
        """The newest activation, which names the serving model; ``None`` before any.

        The one record a caller that only wants the serving model reads: no verdict, no
        directory and no earlier activation.
        """
        return self._activations.latest(task_id)

    def desired_state(self, task_id: str) -> ServingState:
        """Read ``<serving_dir>/<task_id>.toml`` again; raise ``ServingStateError`` when it is not a valid one."""
        return load_serving_state(self._serving_dir, task_id)

    def plan(self, task: TaskDefinition, desired: ServingState | None = None) -> Reconciliation:
        """Decide which model the task should serve, and write nothing.

        ``pending`` is what ``reconcile`` would activate. A caller that also reports the
        desired state passes the one it read; otherwise its file is read now.
        """
        # WHY-NOT(desired_state): 先讀期望狀態檔再讀紀錄；兩者都讀不到時，就緒檢查的 desired_error 才會
        # 指出檔案的問題，而不是固定的 Persistence unavailable。
        asked = desired or self.desired_state(task.task_id)
        return self._reconciler.plan(task, asked, self.snapshot(task.task_id))

    def reconcile(self, task: TaskDefinition) -> Reconciliation:
        """Decide as ``plan`` does, and write the activation when the desired model is verified."""
        desired = self.desired_state(task.task_id)
        return self._reconciler.reconcile(task, desired, self.snapshot(task.task_id))

    def load_serving(self, task: TaskDefinition, serving: RecordedActivation) -> LoadedServingModel:
        """Load the serving model ``serving`` names: a snapshot's ``serving`` or ``serving_activation``.

        Needs no gate verdict. Raises ``ModelNotStoredError``, ``ModelSha256MismatchError``
        or ``ModelNotServableError``, as the other two loads do, and ``ValueError`` for an
        activation of another task.
        """
        _require_same_task(task, serving.activation.task_id)
        loaded = self._load(task, serving.model_sha256, serving.activation.provenance)
        return LoadedServingModel(loaded.model, loaded.sha256, serving)

    def load_platform(
        self, task: TaskDefinition, versions: TaskModelVersions
    ) -> LoadedModel | None:
        """Load the platform model of ``versions``, a snapshot of ``task``; ``None`` before it has one."""
        _require_same_task(task, versions.task_id)
        sha256 = versions.platform_sha256
        return None if sha256 is None else self._load(task, sha256, Provenance.PLATFORM)

    def load_handoff(self, task: TaskDefinition, sha256: str) -> LoadedModel:
        """Load the hand-off package ``sha256`` of ``task``, whatever its records say."""
        return self._load(task, sha256, Provenance.HANDOFF)

    def _load(self, task: TaskDefinition, sha256: str, provenance: Provenance) -> LoadedModel:
        # WHY-NOT(reading): 檢查到載入持同一把鎖；分開持鎖時，保留清理可能在兩者之間刪掉目錄，
        # 接軌已寫生效紀錄而檔案尚未就位時也會誤判為不在存放區。
        with self._store.reading(task.task_id, provenance):
            directory = self._store.verified_directory(task.task_id, sha256, provenance)
            report = check_servability(directory, task, expected_sha256=sha256)
            if not report.servable:
                raise ModelNotServableError(task.task_id, sha256, report)
            return LoadedModel(read_artifact(directory), sha256)

    def check_handoff(
        self, task: TaskDefinition, sha256: str, *, source_revision_on_dev: bool
    ) -> ServabilityReport:
        """The servability check of a hand-off package with the ancestry rule judged; writes no record."""
        return check_servability(
            self._store.directory(task.task_id, sha256, Provenance.HANDOFF),
            task,
            expected_sha256=sha256,
            source_revision_on_dev=lambda _: source_revision_on_dev,
        )

    def serving_model_is_stored(self, task_id: str) -> bool:
        """Whether the newest activation names a stored directory; loads nothing and compares no hash."""
        # WHY-NOT(reading): 不用快照。接軌先寫生效紀錄、再把目錄移到定位，兩步都在這把鎖內；
        # 不持鎖就讀，會把接軌中的模型誤判為不在存放區。
        with self._store.reading(task_id, Provenance.PLATFORM):
            serving = self._activations.latest(task_id)
            return (
                serving is not None
                and self._store.directory(
                    task_id, serving.model_sha256, serving.activation.provenance
                ).is_dir()
            )

    def platform_models_directory(self, task_id: str) -> Path:
        """Where the task's platform models are stored, to name in a message to a person."""
        return self._store.task_directory(task_id, Provenance.PLATFORM)

    def store_platform_model(self, task_id: str, model: DeclaredModel) -> SavedModel:
        """Store a platform training result under the hash of its files, beside the earlier ones.

        Storing makes nothing serve. Files already stored keep the stored copy.
        """
        return self._store.save(task_id, model)

    def store_handoff(self, task_id: str, source: Path) -> SavedModel:
        """Copy a hand-off package into the store and hash the copy; the package itself stays."""
        return self._store.copy_handoff(task_id, source)

    def delete_handoff(self, task_id: str, sha256: str) -> Path:
        """Delete a stored hand-off package and return where it was; its records stay.

        Raises ``ServedHandoffError`` when the task ever served it. Whether it still awaits
        a verdict is for the caller to judge.
        """
        if self.snapshot(task_id).served(sha256):
            raise ServedHandoffError(
                f"{sha256} served {task_id}; a package that served is kept for good"
            )
        return self._store.delete(task_id, sha256, Provenance.HANDOFF)

    def clean_platform_models(
        self,
        task_id: str,
        desired: ServingState,
        *,
        now: datetime,
        retention: timedelta = PLATFORM_MODEL_RETENTION,
    ) -> PlatformModelCleanup:
        """Remove the task's stored platform models that retention no longer keeps."""
        versions = self.snapshot(task_id)
        removed = expired_platform_models(versions, desired, now=now, retention=retention)
        for sha256 in removed:
            self._store.delete(task_id, sha256, Provenance.PLATFORM)
        kept = tuple(
            sha256
            for sha256 in versions.stored_sha256s(Provenance.PLATFORM)
            if sha256 not in removed
        )
        return PlatformModelCleanup(task_id, removed=removed, kept=kept)

    def remove_replaced_platform_model(
        self, task_id: str, replaced_sha256: str, desired: ServingState
    ) -> bool:
        """Remove the platform model a gate winner replaced if it never served; return whether it was.

        Called after the winner's ``passed`` verdict is written and the winner is stored. A
        model with any activation served and waits for ``clean_platform_models``; one that
        is still the platform model, serving or pinned is kept.
        """
        if not goes_when_replaced(self.snapshot(task_id), desired, replaced_sha256):
            return False
        self._store.delete(task_id, replaced_sha256, Provenance.PLATFORM)
        return True

    def adopt_existing(self, task_id: str) -> RecordedActivation | None:
        """Adopt the task's model of the earlier layout, ``<models_root>/<task_id>/`` itself.

        It is moved under its hash; when the task has no activation yet it gets one:
        provenance ``platform``, basis ``grandfathered``, no platform commit. Returns that
        activation, or ``None`` when nothing was registered. A model saved before the
        artifact format stays where it is and the task starts cold. A run interrupted
        anywhere finishes on the next call without a second activation.
        """

        def register(sha256: str) -> RecordedActivation | None:
            if self._activations.latest(task_id) is not None:
                return None
            return self._activate(
                task_id,
                sha256,
                provenance=Provenance.PLATFORM,
                basis=ActivationBasis.GRANDFATHERED,
            )

        return self._store.adopt(task_id, register)

    def _activate(
        self,
        task_id: str,
        sha256: str,
        *,
        provenance: Provenance,
        basis: ActivationBasis,
        basis_record_id: int | None = None,
        platform_commit: str | None = None,
    ) -> RecordedActivation:
        """Append an activation: the only place one is written. Does not check that ``sha256`` is stored."""
        return self._activations.append(
            Activation(
                task_id=task_id,
                model_sha256=sha256,
                provenance=provenance,
                basis=basis,
                basis_record_id=basis_record_id,
                platform_commit=platform_commit,
                activated_at=self._clock(),
            )
        )


def _require_same_task(task: TaskDefinition, task_id: str) -> None:
    if task_id != task.task_id:
        raise ValueError(f"the model versions of {task_id} cannot load a model of {task.task_id}")


def open_model_versions(
    engine: Engine,
    *,
    models_root: Path,
    handoffs_root: Path,
    serving_dir: Path,
    clock: Callable[[], datetime] = taiwan_now,
) -> ModelVersions:
    """The model versions recorded in ``engine`` and stored under the two roots.

    ``models_root`` holds the platform models, ``handoffs_root`` the hand-off packages
    and ``serving_dir`` the desired-state files; ``clock`` stamps the activations written.
    Creates, moves and adopts nothing.
    """
    return ModelVersions(
        ModelStore(models_root=models_root, handoffs_root=handoffs_root),
        ActivationStore(engine),
        GateVerdictStore(engine),
        WorktreeUpdateStore(engine),
        serving_dir=serving_dir,
        clock=clock,
    )
