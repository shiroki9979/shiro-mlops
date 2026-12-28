"""Evaluating hand-off packages: the servability check, then the gate against the serving model.

A package submitted with ``python -m shiro_mlops.handoff submit`` is first parsed in a run
the ``handoff_evaluation`` sensor launches, never in the API (ADR-0020 §2.3, §2.7 and the
2026-11-30 notes). ``HandoffEvaluator.due`` decides what the sensor picks up:

- ``submitted``: a submission newer than the package's latest servability check. The
  run checks it (the ancestry check of that submission answers
  ``servability-source-revision-not-on-dev``) and, when it is servable and has no
  verdict yet, gates it against the serving model (the naive baseline before any).
  Submitting the same bytes again checks them again but keeps their verdicts.
- ``inconclusive``: a servable package whose newest verdict is ``inconclusive``, against
  the model serving at that moment. The first verdict reached on enough data is final.
- ``stale_pin``: the desired state pins the package and its ``passed`` verdict is stale
  (``ModelVersions.plan`` rejects it as ``reconcile-stale-verdict``). It is gated against the serving
  model, still strictly better or ``failed`` for good; an ``inconclusive`` against it
  makes the package pending, as above. A stale pass that is not pinned is never
  evaluated again.

Each due evaluation carries the run key that keeps the sensor from launching it twice.
A package whose newest verdict is ``inconclusive`` is evaluated again at most once a
day, pinned or not: never on a day that verdict was reached (``_judged_on``), and under
one run key per package and day (``_reevaluation``), so the sensor launches one run
whichever reason is due first and whatever model serves later that day. A pinned
package whose newest verdict is the stale pass does not wait for the next day: its run
key names that pass (``_stale_pass_evaluation``), and the verdict the run appends ends
it, so each stale pass is evaluated once.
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
from shiro_mlops.tasks.gate import Contender, GateMatch, GateOutcome, gate_candidate
from shiro_mlops.tasks.model_store import load_model_with_sha256, model_directory
from shiro_mlops.tasks.model_versions import ModelVersions
from shiro_mlops.tasks.reconciler import ReconcileRejection
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityReport, check_servability
from shiro_mlops.tasks.serving_state import ServingState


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
    """Whether a verdict is still to come: unchecked, or servable and not yet gated or pending."""
    if needs_check(submissions, checks):
        return True
    return (
        bool(checks)
        and checks[-1].check.servable
        and (not verdicts or pending_since(verdicts) is not None)
    )


def pending_since(verdicts: Sequence[RecordedGateVerdict]) -> datetime | None:
    """When a package whose newest verdict is ``inconclusive`` became pending, else ``None``.

    That is the first of the trailing run of ``inconclusive`` verdicts: a stale pass
    judged ``inconclusive`` against a new opponent is pending again from then.
    """
    since = None
    for recorded in reversed(verdicts):
        if recorded.verdict.verdict is not Verdict.INCONCLUSIVE:
            break
        since = recorded.verdict.evaluated_at
    return since


def _judged_on(verdicts: Sequence[RecordedGateVerdict], day: date) -> bool:
    """Whether the newest of a package's verdicts was reached on ``day`` or later."""
    return bool(verdicts) and verdicts[-1].verdict.evaluated_at.date() >= day


class HandoffEvaluator:
    """Decide which packages are due and evaluate one."""

    def __init__(
        self,
        models: ModelVersions,
        records: HandoffRecords,
        *,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        self._models = models
        self._records = records
        self._clock = clock

    def due(self, tasks: Mapping[str, TaskDefinition], *, today: date) -> list[DueEvaluation]:
        """Every package of a deployed task due for evaluation, in submission order; one each.

        Reads each task's desired state again and raises ``ServingStateError`` when one is
        not valid.
        """
        found: dict[tuple[str, str], DueEvaluation] = {}
        for submitted in self._records.handoffs.history():
            task_id, sha256 = submitted.handoff.task_id, submitted.handoff.model_sha256
            if task_id in tasks and (task_id, sha256) not in found:
                due = self._due_by_records(task_id, sha256, today=today)
                if due is not None:
                    found[(task_id, sha256)] = due
        for task_id in sorted(tasks):
            state = self._models.desired_state(task_id)
            if state.pinned_model is None:
                continue
            key = (task_id, state.pinned_model)
            if key in found and found[key].reason is EvaluationReason.SUBMITTED:
                continue
            stale_pin = self._stale_pin(tasks[task_id], state, today=today)
            if stale_pin is not None:
                found[key] = stale_pin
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
        if reason is EvaluationReason.INCONCLUSIVE and pending_since(verdicts) is None:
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
            and not _judged_on(verdicts, today)
        ):
            return _reevaluation(task_id, sha256, EvaluationReason.INCONCLUSIVE, today)
        return None

    def _stale_pin(
        self, task: TaskDefinition, state: ServingState, *, today: date
    ) -> DueEvaluation | None:
        """The evaluation of the pin whose pass is stale, unless it is pending and judged today."""
        plan = self._models.plan(task, state)
        if plan.rejection is not ReconcileRejection.STALE_VERDICT or state.pinned_model is None:
            return None
        verdicts = self._records.verdicts.for_candidate(task.task_id, state.pinned_model)
        if pending_since(verdicts) is None:
            return _stale_pass_evaluation(task.task_id, state.pinned_model, verdicts[-1], today)
        if _judged_on(verdicts, today):
            return None
        return _reevaluation(task.task_id, state.pinned_model, EvaluationReason.STALE_PIN, today)

    def _check(self, task: TaskDefinition, sha256: str) -> ServabilityReport:
        submissions = self._records.handoffs.for_model(sha256)
        on_dev = bool(submissions) and submissions[-1].handoff.source_revision_on_dev
        directory = model_directory(
            self._models.store.root_for(Provenance.HANDOFF), task.task_id, sha256
        )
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
            self._models.store.root_for(Provenance.HANDOFF), task, sha256
        ).model
        serving = self._models.store.activations.latest(task.task_id)
        opponent = None
        if serving is not None:
            loaded = load_model_with_sha256(
                self._models.store.root_for(serving.activation.provenance),
                task,
                serving.model_sha256,
            )
            opponent = Contender(serving.model_sha256, loaded.model)
        match = GateMatch(
            task, Contender(sha256, candidate), opponent, Provenance.HANDOFF, as_of=as_of
        )
        return gate_candidate(match, runtime, self._records.verdicts, clock=self._clock)


def _reevaluation(
    task_id: str, sha256: str, reason: EvaluationReason, today: date
) -> DueEvaluation:
    """A re-evaluation, named by the day alone so the sensor launches one a day whatever the reason."""
    return DueEvaluation(
        task_id, sha256, reason, f"{task_id}/{sha256}/reevaluation/{today.isoformat()}"
    )


def _stale_pass_evaluation(
    task_id: str, sha256: str, stale_pass: RecordedGateVerdict, today: date
) -> DueEvaluation:
    """The evaluation that replaces ``stale_pass``, the newest verdict of a pinned package.

    The run key names the pass, so the sensor launches one run for it whatever day it
    was reached and whatever re-evaluation already ran that day; the verdict that run
    appends is newer than the pass, so the same pass is never due again. The day is in
    the key so that a run that ended without a verdict is launched again the next day.
    """
    return DueEvaluation(
        task_id,
        sha256,
        EvaluationReason.STALE_PIN,
        f"{task_id}/{sha256}/stale-pass/{stale_pass.id}/{today.isoformat()}",
    )
