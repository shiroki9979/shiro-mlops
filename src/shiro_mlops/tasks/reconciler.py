"""The reconciler (核對): which model each ML task should serve, written as an activation once verified.

It compares a task's desired state (``serving/<task_id>.toml``, see
``shiro_mlops.tasks.serving_state``) with the platform records and the stored artifacts
(ADR-0020 §2.4):

- Nothing pinned: the platform model serves (``shiro_mlops.tasks.platform_model``). It
  passed the gate when it became the platform model, so no gate is applied again;
  unpinning writes its activation with the basis that made it the platform model.
- A pinned hand-off package that has not served: it must be stored under
  ``DATA_DIR/handoffs`` and hash to its name, hold a ``passed`` verdict that still holds
  against the serving model (``tasks.gate.verdict_holds``), and pass the servability
  check. A pass reached against another opponent or scorer version is stale: the pin
  waits for the re-evaluation (the ``handoff_evaluation`` sensor) and the next reconciliation decides
  by the new verdict.
- A pinned SHA-256 that has served this task before is a rollback (ADR-0020 §2.5): of
  whichever provenance its newest activation had, exempt from the gate but checked for
  servability again, and written with basis ``rollback`` referring to that activation.
  A rollback of a platform model makes it the platform model again
  (``shiro_mlops.tasks.platform_model``). A platform model that never served cannot be
  pinned: it is looked for among the hand-off packages and is not stored there.
- A task without ``[training]`` has no platform model, so it must pin one; nothing
  pinned is rejected as ``reconcile-pin-required``.

Every activation it writes carries the commit of the newest worktree update record
(``WorktreeUpdateStore.latest_commit()``), ``None`` before the first. A rejected desired
state writes nothing: the serving model keeps serving and the rejection's code says
why (``ReconcileRejection``). ``Reconciler.plan`` decides without writing, so the smoke
check and monitoring report the same decision the sensor acts on.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from shiro_mlops.data.activation_store import ActivationBasis, Provenance, RecordedActivation
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict, Verdict
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.gate import standing_verdict
from shiro_mlops.tasks.model_store import ModelStore, model_directory, model_directory_sha256
from shiro_mlops.tasks.output_contracts import get_output_contract
from shiro_mlops.tasks.platform_model import platform_model
from shiro_mlops.tasks.servability import check_servability
from shiro_mlops.tasks.serving_state import ServingState, pinned_only_problem


class ReconcileRejection(StrEnum):
    """Why a desired state did not take effect; listed in docs/reference/ml-tasks.md §9."""

    MODEL_NOT_STORED = "reconcile-model-not-stored"
    SHA256_MISMATCH = "reconcile-sha256-mismatch"
    NOT_SERVABLE = "reconcile-not-servable"
    NO_PASSING_VERDICT = "reconcile-no-passing-verdict"
    STALE_VERDICT = "reconcile-stale-verdict"
    PIN_REQUIRED = "reconcile-pin-required"


class ReconcileOutcome(StrEnum):
    """What one reconciliation found or did.

    ``pending`` is only ever planned: the desired model is verified and the next
    ``Reconciler.reconcile`` activates it. ``nothing_to_serve`` means nothing is pinned
    and the task has no platform model yet; whatever serves keeps serving.
    """

    IN_EFFECT = "in_effect"
    ACTIVATED = "activated"
    PENDING = "pending"
    REJECTED = "rejected"
    NOTHING_TO_SERVE = "nothing_to_serve"


@dataclass(frozen=True)
class Reconciliation:
    """One task's decision: the desired and the serving SHA-256, and the outcome.

    ``rejection`` is set exactly when ``outcome`` is ``rejected``; ``activation`` exactly
    when it is ``activated``. ``detail`` explains the outcome to a person.
    """

    task_id: str
    outcome: ReconcileOutcome
    desired_sha256: str | None
    serving_sha256: str | None
    detail: str
    rejection: ReconcileRejection | None = None
    activation: RecordedActivation | None = None

    def summary(self) -> str:
        """One line: task, outcome (with the rejection code) and detail."""
        outcome = self.outcome.value.replace("_", " ")
        if self.rejection is not None:
            outcome = f"{outcome} {self.rejection.value}"
        return f"{self.task_id}: {outcome}: {self.detail}"


@dataclass(frozen=True)
class _Target:
    sha256: str
    provenance: Provenance
    basis: ActivationBasis
    basis_record_id: int | None


@dataclass(frozen=True)
class _NoPass:
    rejection: ReconcileRejection
    detail: str


class Reconciler:
    """Decide and write the activations of the platform's tasks.

    ``models`` needs its ``handoffs_root`` to find pinned hand-off packages.
    """

    def __init__(
        self,
        models: ModelStore,
        verdicts: GateVerdictStore,
        worktree_updates: WorktreeUpdateStore,
    ) -> None:
        self._models = models
        self._verdicts = verdicts
        self._worktree_updates = worktree_updates

    def plan(self, task: TaskDefinition, desired: ServingState) -> Reconciliation:
        """Decide without writing; ``pending`` is what ``reconcile`` would activate."""
        serving_sha256, decided = self._decide(task, desired)
        if isinstance(decided, Reconciliation):
            return decided
        return Reconciliation(
            task.task_id,
            ReconcileOutcome.PENDING,
            desired_sha256=decided.sha256,
            serving_sha256=serving_sha256,
            detail=_replacement(decided, serving_sha256),
        )

    def reconcile(self, task: TaskDefinition, desired: ServingState) -> Reconciliation:
        """Decide, and write the activation when the desired model is verified and not serving."""
        serving_sha256, decided = self._decide(task, desired)
        if isinstance(decided, Reconciliation):
            return decided
        activation = self._models.record_activation(
            task.task_id,
            decided.sha256,
            provenance=decided.provenance,
            basis=decided.basis,
            basis_record_id=decided.basis_record_id,
            platform_commit=self._worktree_updates.latest_commit(),
        )
        return Reconciliation(
            task.task_id,
            ReconcileOutcome.ACTIVATED,
            desired_sha256=decided.sha256,
            serving_sha256=decided.sha256,
            detail=f"{_replacement(decided, serving_sha256)}; activation {activation.id} written",
            activation=activation,
        )

    def _decide(
        self, task: TaskDefinition, desired: ServingState
    ) -> tuple[str | None, _Target | Reconciliation]:
        serving = self._models.activations.latest(task.task_id)
        serving_sha256 = None if serving is None else serving.model_sha256
        if desired.pinned_model is None and task.training is None:
            return serving_sha256, Reconciliation(
                task.task_id,
                ReconcileOutcome.REJECTED,
                desired_sha256=None,
                serving_sha256=serving_sha256,
                detail=(
                    f"{pinned_only_problem(task, desired)}; "
                    f"{serving_sha256 or 'nothing'} keeps serving"
                ),
                rejection=ReconcileRejection.PIN_REQUIRED,
            )
        if desired.pinned_model is None:
            return serving_sha256, self._platform_target(task, serving_sha256)
        return serving_sha256, self._pinned_target(task, desired.pinned_model, serving_sha256)

    def _platform_target(
        self, task: TaskDefinition, serving_sha256: str | None
    ) -> _Target | Reconciliation:
        platform = platform_model(
            task.task_id, activations=self._models.activations, verdicts=self._verdicts
        )
        if platform is None:
            return Reconciliation(
                task.task_id,
                ReconcileOutcome.NOTHING_TO_SERVE,
                desired_sha256=None,
                serving_sha256=serving_sha256,
                detail="nothing is pinned and no training result has become the platform model",
            )
        target = _Target(
            platform.sha256, Provenance.PLATFORM, platform.basis, platform.basis_record_id
        )
        return self._verified(task, target, serving_sha256, needs_pass=False)

    def _pinned_target(
        self, task: TaskDefinition, pinned: str, serving_sha256: str | None
    ) -> _Target | Reconciliation:
        served = self._latest_activation_of(task, pinned)
        if served is not None:
            target = _Target(
                pinned, served.activation.provenance, ActivationBasis.ROLLBACK, served.id
            )
            return self._verified(task, target, serving_sha256, needs_pass=False)
        target = _Target(pinned, Provenance.HANDOFF, ActivationBasis.GATE, None)
        return self._verified(task, target, serving_sha256, needs_pass=True)

    def _latest_activation_of(self, task: TaskDefinition, sha256: str) -> RecordedActivation | None:
        """The newest activation of ``sha256`` for the task: what a rollback to it refers to."""
        served = [
            recorded
            for recorded in self._models.activations.history(task.task_id)
            if recorded.model_sha256 == sha256
        ]
        return served[-1] if served else None

    def _verified(
        self,
        task: TaskDefinition,
        target: _Target,
        serving_sha256: str | None,
        *,
        needs_pass: bool,
    ) -> _Target | Reconciliation:
        """Stored, hashing to its name, holding a pass where needed, servable; in that order."""

        def rejected(rejection: ReconcileRejection, detail: str) -> Reconciliation:
            return Reconciliation(
                task.task_id,
                ReconcileOutcome.REJECTED,
                desired_sha256=target.sha256,
                serving_sha256=serving_sha256,
                detail=f"{detail}; {serving_sha256 or 'nothing'} keeps serving",
                rejection=rejection,
            )

        if target.sha256 == serving_sha256:
            return Reconciliation(
                task.task_id,
                ReconcileOutcome.IN_EFFECT,
                desired_sha256=target.sha256,
                serving_sha256=serving_sha256,
                detail=f"{target.sha256} serves as desired",
            )
        directory = self._directory(task, target)
        if directory is None or not directory.is_dir():
            return rejected(ReconcileRejection.MODEL_NOT_STORED, self._not_stored(task, target))
        actual = model_directory_sha256(directory)
        if actual != target.sha256:
            return rejected(
                ReconcileRejection.SHA256_MISMATCH,
                f"{directory} hashes to {actual}, not its name",
            )
        if needs_pass:
            found = self._holding_pass(task, target.sha256, serving_sha256)
            if isinstance(found, _NoPass):
                return rejected(found.rejection, found.detail)
            target = _Target(target.sha256, target.provenance, target.basis, found.id)
        report = check_servability(directory, task)
        if not report.servable:
            return rejected(ReconcileRejection.NOT_SERVABLE, report.to_text().replace("\n", " "))
        return target

    def _not_stored(self, task: TaskDefinition, target: _Target) -> str:
        detail = f"no {target.provenance.value} model {target.sha256} is stored for the task"
        if target.basis is ActivationBasis.ROLLBACK and target.provenance is Provenance.PLATFORM:
            return f"{detail}; the platform model cleanup removed it after it stopped serving"
        platform = model_directory(self._models.root, task.task_id, target.sha256)
        if target.provenance is Provenance.HANDOFF and platform.is_dir():
            return (
                f"{detail}; it is a platform model that never served this task, so pinning "
                "it is no rollback (unpin to serve the platform model)"
            )
        return detail

    def _directory(self, task: TaskDefinition, target: _Target) -> Path | None:
        if target.provenance is Provenance.HANDOFF and self._models.handoffs_root is None:
            return None
        return model_directory(
            self._models.root_for(target.provenance), task.task_id, target.sha256
        )

    def _holding_pass(
        self, task: TaskDefinition, candidate: str, serving_sha256: str | None
    ) -> RecordedGateVerdict | _NoPass:
        """The pass that lets ``candidate`` replace the serving model, or why there is none."""
        verdicts = self._verdicts.for_candidate(task.task_id, candidate)
        standing = standing_verdict(
            verdicts,
            opponent_sha256=serving_sha256,
            scorer_version=get_output_contract(task.output_contract).scorer_version,
        )
        opponent = serving_sha256 or "the naive baseline"
        if standing is not None and standing.verdict.verdict is Verdict.PASSED:
            return standing
        if standing is not None:
            return _NoPass(
                ReconcileRejection.NO_PASSING_VERDICT,
                f"{candidate} failed the gate (verdict {standing.id}), which is final",
            )
        if any(recorded.verdict.verdict is Verdict.PASSED for recorded in verdicts):
            return _NoPass(
                ReconcileRejection.STALE_VERDICT,
                f"{candidate} passed against another opponent or scorer version, not "
                f"against {opponent}; waiting for its re-evaluation",
            )
        latest = (
            f" (latest: {verdicts[-1].verdict.verdict.value}, verdict {verdicts[-1].id})"
            if verdicts
            else ""
        )
        return _NoPass(
            ReconcileRejection.NO_PASSING_VERDICT,
            f"{candidate} has no passing verdict against {opponent}{latest}",
        )


def _replacement(target: _Target, serving_sha256: str | None) -> str:
    return (
        f"{target.provenance.value} model {target.sha256} is verified and replaces "
        f"{serving_sha256 or 'nothing'}"
    )
