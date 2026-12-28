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
of the earlier layout (``ModelStore.adopt_existing``) is a separate step only the
Dagster entry points take.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar, cast

from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import ActivationStore, Provenance, RecordedActivation
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.tasks.artifact import read_artifact
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.model_store import LoadedModel, ModelStore, shared_lock, verified_directory
from shiro_mlops.tasks.platform_model import PlatformModel, platform_model
from shiro_mlops.tasks.reconciler import Reconciler, Reconciliation
from shiro_mlops.tasks.servability import ServabilityReport, check_servability
from shiro_mlops.tasks.serving_state import ServingState, load_serving_state

_RecordT = TypeVar("_RecordT")


class ModelNotServableError(ValueError):
    """The stored model fails the servability check, so it is not loaded; ``report`` is that check's."""

    def __init__(self, task_id: str, sha256: str, report: ServabilityReport) -> None:
        super().__init__(f"model {sha256} of {task_id} is {report.to_text()}")
        self.report = report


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

    ``store`` is for the callers that still write or adopt through ``ModelStore``.
    ``serving_dir`` holds the desired-state files; no snapshot reads them.
    """

    def __init__(
        self,
        store: ModelStore,
        verdicts: GateVerdictStore,
        worktree_updates: WorktreeUpdateStore,
        *,
        serving_dir: Path,
    ) -> None:
        self.store = store
        self._serving_dir = serving_dir
        self._verdicts = verdicts
        self._reconciler = Reconciler(store, worktree_updates)

    def snapshot(self, task_id: str) -> TaskModelVersions:
        """Read the task's stored directories, activations and gate verdicts, each once."""
        # WHY-NOT(stored): 先列出目錄再讀紀錄；訓練先寫判定才存放，因此讀紀錄時一定看得到列出的每一份的判定。
        # 反過來讀，保留清理會把剛存放的平台模型當成從未服務過的舊模型刪掉。
        stored = frozenset(
            (provenance, sha256)
            for provenance in Provenance
            for sha256 in self.store.stored_sha256s(task_id, provenance)
        )
        return TaskModelVersions(
            task_id,
            history=self.store.activations.history(task_id),
            verdicts=self._verdicts.history(task_id),
            stored=stored,
        )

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

    def load_serving(
        self, task: TaskDefinition, versions: TaskModelVersions
    ) -> LoadedServingModel | None:
        """Load the serving model of ``versions``, a snapshot of ``task``; ``None`` before any activation.

        Raises ``ModelNotStoredError``, ``ModelSha256MismatchError`` or
        ``ModelNotServableError``, as the other two loads do.
        """
        serving = versions.serving
        if serving is None:
            return None
        loaded = self._load(task, serving.model_sha256, serving.activation.provenance)
        return LoadedServingModel(loaded.model, loaded.sha256, serving)

    def load_platform(
        self, task: TaskDefinition, versions: TaskModelVersions
    ) -> LoadedModel | None:
        """Load the platform model of ``versions``, a snapshot of ``task``; ``None`` before it has one."""
        sha256 = versions.platform_sha256
        return None if sha256 is None else self._load(task, sha256, Provenance.PLATFORM)

    def load_handoff(self, task: TaskDefinition, sha256: str) -> LoadedModel:
        """Load the hand-off package ``sha256`` of ``task``, whatever its records say."""
        return self._load(task, sha256, Provenance.HANDOFF)

    def _load(self, task: TaskDefinition, sha256: str, provenance: Provenance) -> LoadedModel:
        root = self.store.root_for(provenance)
        # WHY-NOT(shared_lock): 檢查到載入持同一把鎖；分開持鎖時，保留清理可能在兩者之間刪掉目錄，
        # 接軌已寫生效紀錄而檔案尚未就位時也會誤判為不在存放區。
        with shared_lock(root, task.task_id):
            directory = verified_directory(root, task.task_id, sha256)
            report = check_servability(directory, task, expected_sha256=sha256)
            if not report.servable:
                raise ModelNotServableError(task.task_id, sha256, report)
            return LoadedModel(read_artifact(directory), sha256)


def open_model_versions(
    engine: Engine, *, models_root: Path, handoffs_root: Path, serving_dir: Path
) -> ModelVersions:
    """The model versions recorded in ``engine`` and stored under the two roots.

    ``models_root`` holds the platform models, ``handoffs_root`` the hand-off packages
    and ``serving_dir`` the desired-state files. Creates, moves and adopts nothing.
    """
    return ModelVersions(
        ModelStore(models_root, ActivationStore(engine), handoffs_root=handoffs_root),
        GateVerdictStore(engine),
        WorktreeUpdateStore(engine),
        serving_dir=serving_dir,
    )
