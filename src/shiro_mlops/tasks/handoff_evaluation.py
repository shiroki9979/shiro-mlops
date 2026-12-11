"""Evaluating hand-off packages: the servability check, then the gate against the serving model.

A package submitted with ``python -m shiro_mlops.handoff submit`` is first parsed in a run
the ``handoff_evaluation`` sensor launches, never in the API (ADR-0020 §2.3, §2.7 and the
2026-11-30 notes). ``HandoffEvaluator.due`` decides what the sensor picks up:

- ``submitted``: a submission newer than the package's latest servability check. The
  run checks it (the ancestry check of that submission answers
  ``servability-source-revision-not-on-dev``) and, when it is servable and has no
  verdict yet, gates it against the serving model (the naive baseline before any).
  Submitting the same bytes again checks them again but keeps their verdicts.
- ``inconclusive``: a servable package whose verdicts are all ``inconclusive``, once a
  day, against the model serving at that moment. The first verdict reached on enough
  data is final.
- ``stale_pin``: the desired state pins the package and its ``passed`` verdict is stale
  (the reconciler plans ``reconcile-stale-verdict``). It is gated against the serving
  model, still strictly better or ``failed`` for good; an ``inconclusive`` against it is
  gated again the next day, as above. A stale pass that is not pinned is never
  evaluated again.

Each due evaluation carries the run key that keeps the sensor from launching it twice.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict, Verdict
from shiro_mlops.data.handoff_store import HandoffStore, RecordedHandoff
from shiro_mlops.data.servability_report_store import (
    RecordedServabilityCheck,
    ServabilityReportStore,
)
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.gate import Contender, GateOutcome, gate_candidate
from shiro_mlops.tasks.model_store import ModelStore, load_model_with_sha256, model_directory
from shiro_mlops.tasks.output_contracts import get_output_contract
from shiro_mlops.tasks.reconciler import Reconciler, ReconcileRejection
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityReport, check_servability
from shiro_mlops.tasks.serving_state import ServingState

FINAL_VERDICTS = frozenset({Verdict.PASSED, Verdict.FAILED})


class EvaluationReason(StrEnum):
    """Why a package is evaluated; in priority order when several apply."""

    SUBMITTED = "submitted"
    STALE_PIN = "stale_pin"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class DueEvaluation:
    """One package to evaluate; ``run_key`` names this evaluation so it is launched once."""

    task_id: str
    model_sha256: str
    reason: EvaluationReason
    run_key: str


@dataclass(frozen=True)
class HandoffEvaluation:
    """What one run did: the check it recorded and the verdict that stands, if any.

    ``servability`` is ``None`` when the reason did not call for a check; ``gate`` is
    ``None`` when the package was not gated (not servable, or a verdict was kept).
    """

    servability: ServabilityReport | None
    gate: GateOutcome | None


@dataclass(frozen=True)
class HandoffRecords:
    """The platform records a hand-off is judged by."""

    handoffs: HandoffStore
    reports: ServabilityReportStore
    verdicts: GateVerdictStore
    worktree_updates: WorktreeUpdateStore


def needs_check(
    submissions: Sequence[RecordedHandoff], checks: Sequence[RecordedServabilityCheck]
) -> bool:
    """Whether the newest submission came after the newest servability check of the package."""
    if not submissions:
        return False
    if not checks:
        return True
    return checks[-1].check.checked_at < submissions[-1].handoff.submitted_at


def awaiting_verdict(
    submissions: Sequence[RecordedHandoff],
    checks: Sequence[RecordedServabilityCheck],
    verdicts: Sequence[RecordedGateVerdict],
) -> bool:
    """Whether a verdict is still to come: unchecked, or servable without a final verdict."""
    if needs_check(submissions, checks):
        return True
    return (
        bool(checks)
        and checks[-1].check.servable
        and not any(recorded.verdict.verdict in FINAL_VERDICTS for recorded in verdicts)
    )


def pending_since(verdicts: Sequence[RecordedGateVerdict]) -> datetime | None:
    """When a package became pending: its first verdict, when every verdict is ``inconclusive``."""
    if not verdicts or any(
        recorded.verdict.verdict is not Verdict.INCONCLUSIVE for recorded in verdicts
    ):
        return None
    return verdicts[0].verdict.evaluated_at


class HandoffEvaluator:
    """Decide which packages are due and evaluate one; ``models`` needs its ``handoffs_root``."""

    def __init__(
        self,
        models: ModelStore,
        records: HandoffRecords,
        *,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        self._models = models
        self._records = records
        self._reconciler = Reconciler(models, records.verdicts, records.worktree_updates)
        self._clock = clock

    def due(
        self,
        tasks: Mapping[str, TaskDefinition],
        states: Mapping[str, ServingState],
        *,
        today: date,
    ) -> list[DueEvaluation]:
        """Every package of a deployed task due for evaluation, in submission order."""
        found: dict[tuple[str, str], DueEvaluation] = {}
        for submitted in self._records.handoffs.history():
            task_id, sha256 = submitted.handoff.task_id, submitted.handoff.model_sha256
            if task_id in tasks and (task_id, sha256) not in found:
                due = self._due_by_records(task_id, sha256, today=today)
                if due is not None:
                    found[(task_id, sha256)] = due
        for task_id in sorted(tasks):
            state = states.get(task_id)
            if state is None or state.pinned_model is None:
                continue
            key = (task_id, state.pinned_model)
            if key in found and found[key].reason is EvaluationReason.SUBMITTED:
                continue
            stale = self._stale_pin(tasks[task_id], state, today=today)
            if stale is not None:
                found[key] = stale
        return list(found.values())

    def evaluate(
        self,
        task: TaskDefinition,
        sha256: str,
        reason: EvaluationReason,
        runtime: TaskRuntime,
        *,
        as_of: datetime,
    ) -> HandoffEvaluation:
        """Run the evaluation ``reason`` calls for and record what it found."""
        verdicts = self._records.verdicts.for_candidate(task.task_id, sha256)
        if reason is EvaluationReason.SUBMITTED:
            report = self._check(task, sha256)
            if not report.servable or verdicts:
                return HandoffEvaluation(report, None)
            return HandoffEvaluation(report, self._gate(task, sha256, runtime, as_of=as_of))
        if reason is EvaluationReason.INCONCLUSIVE and any(
            recorded.verdict.verdict in FINAL_VERDICTS for recorded in verdicts
        ):
            return HandoffEvaluation(None, None)
        return HandoffEvaluation(None, self._gate(task, sha256, runtime, as_of=as_of))

    def _due_by_records(self, task_id: str, sha256: str, *, today: date) -> DueEvaluation | None:
        submissions = tuple(
            submitted
            for submitted in self._records.handoffs.for_model(sha256)
            if submitted.handoff.task_id == task_id
        )
        checks = self._records.reports.for_model(task_id, sha256)
        if needs_check(submissions, checks):
            return DueEvaluation(
                task_id,
                sha256,
                EvaluationReason.SUBMITTED,
                f"{task_id}/{sha256}/submitted/{submissions[-1].id}",
            )
        verdicts = self._records.verdicts.for_candidate(task_id, sha256)
        if (
            checks[-1].check.servable
            and pending_since(verdicts) is not None
            and verdicts[-1].verdict.evaluated_at.date() < today
        ):
            return DueEvaluation(
                task_id,
                sha256,
                EvaluationReason.INCONCLUSIVE,
                f"{task_id}/{sha256}/inconclusive/{today.isoformat()}",
            )
        return None

    def _stale_pin(
        self, task: TaskDefinition, state: ServingState, *, today: date
    ) -> DueEvaluation | None:
        """Due once a day while the pin's pass is stale; not on a day it was already judged.

        The only verdict against the serving model a stale pin can hold is ``inconclusive``
        (a pass would hold, a ``failed`` is final), so a judged day waits for tomorrow.
        """
        plan = self._reconciler.plan(task, state)
        if plan.rejection is not ReconcileRejection.STALE_VERDICT or state.pinned_model is None:
            return None
        scorer_version = get_output_contract(task.output_contract).scorer_version
        against_serving = [
            recorded.verdict.evaluated_at.date()
            for recorded in self._records.verdicts.for_candidate(task.task_id, state.pinned_model)
            if recorded.verdict.opponent_sha256 == plan.serving_sha256
            and recorded.verdict.scorer_version == scorer_version
        ]
        if against_serving and against_serving[-1] >= today:
            return None
        return DueEvaluation(
            task.task_id,
            state.pinned_model,
            EvaluationReason.STALE_PIN,
            f"{task.task_id}/{state.pinned_model}/stale_pin/"
            f"{plan.serving_sha256 or 'naive'}/{scorer_version}/{today.isoformat()}",
        )

    def _check(self, task: TaskDefinition, sha256: str) -> ServabilityReport:
        submissions = self._records.handoffs.for_model(sha256)
        on_dev = bool(submissions) and submissions[-1].handoff.source_revision_on_dev
        directory = model_directory(self._models.root_for(Provenance.HANDOFF), task.task_id, sha256)
        report = check_servability(
            directory, task, expected_sha256=sha256, source_revision_on_dev=lambda _: on_dev
        )
        self._records.reports.record(
            task.task_id,
            sha256,
            provenance=Provenance.HANDOFF,
            stage=report.stage.value,
            violations=tuple(
                {"rule": v.rule.value, "path": v.path, "message": v.message}
                for v in report.violations
            ),
            platform_commit=self._records.worktree_updates.latest_commit(),
        )
        return report

    def _gate(
        self, task: TaskDefinition, sha256: str, runtime: TaskRuntime, *, as_of: datetime
    ) -> GateOutcome:
        """Gate the package against the model serving now, the naive baseline before any."""
        candidate = load_model_with_sha256(
            self._models.root_for(Provenance.HANDOFF), task, sha256
        ).model
        serving = self._models.activations.latest(task.task_id)
        opponent = None
        if serving is not None:
            loaded = load_model_with_sha256(
                self._models.root_for(serving.activation.provenance), task, serving.model_sha256
            )
            opponent = Contender(serving.model_sha256, loaded.model)
        return gate_candidate(
            task,
            Contender(sha256, candidate),
            opponent,
            runtime,
            self._records.verdicts,
            provenance=Provenance.HANDOFF,
            as_of=as_of,
            clock=self._clock,
        )
