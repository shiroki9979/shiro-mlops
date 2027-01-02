"""Which hand-off packages are due for evaluation, and what each reason calls for.

A package submitted with ``python -m shiro_mlops.handoff submit`` is first parsed in a run
the ``handoff_evaluation`` sensor launches, never in the API (ADR-0020 §2.3, §2.7 and the
2026-11-30 notes). The run checks and gates it through ``CandidateEvaluator``
(``shiro_mlops.ml_tasks.candidate_evaluation``). ``HandoffEvaluator.due`` decides what the
sensor picks up:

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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict, Verdict
from shiro_mlops.data.handoff_store import HandoffStore, RecordedHandoff
from shiro_mlops.data.servability_report_store import (
    RecordedServabilityCheck,
    ServabilityReportStore,
)
from shiro_mlops.ml_tasks.candidate_evaluation import CandidateEvaluator
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.gate import GateOutcome
from shiro_mlops.ml_tasks.model_versions import ModelVersions
from shiro_mlops.ml_tasks.reconciler import ReconcileRejection
from shiro_mlops.ml_tasks.runner import TaskRuntime
from shiro_mlops.ml_tasks.servability import ServabilityReport
from shiro_mlops.ml_tasks.serving_state import ServingState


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
    """The platform records that decide which packages are due."""

    handoffs: HandoffStore
    reports: ServabilityReportStore
    verdicts: GateVerdictStore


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
    """Decide which packages are due, and have ``candidates`` evaluate one as its reason asks."""

    def __init__(
        self, models: ModelVersions, candidates: CandidateEvaluator, records: HandoffRecords
    ) -> None:
        self._models = models
        self._candidates = candidates
        self._records = records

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
        """Run the evaluation ``reason`` calls for; what it found is recorded.

        An ``inconclusive`` whose newest verdict is no longer that has nothing left to do.
        """
        if reason is EvaluationReason.SUBMITTED:
            checked = self._candidates.evaluate_handoff(
                task,
                sha256,
                runtime,
                source_revision_on_dev=self._source_revision_on_dev(sha256),
                as_of=as_of,
            )
            return HandoffEvaluation(checked.servability, checked.gate)
        if reason is EvaluationReason.INCONCLUSIVE:
            verdicts = self._records.verdicts.for_candidate(task.task_id, sha256)
            if pending_since(verdicts) is None:
                return HandoffEvaluation(None, None)
        return HandoffEvaluation(
            None, self._candidates.reevaluate_handoff(task, sha256, runtime, as_of=as_of)
        )

    def _source_revision_on_dev(self, sha256: str) -> bool:
        """Whether the newest submission found the package's source revision on ``dev``."""
        submissions = self._records.handoffs.for_model(sha256)
        return bool(submissions) and submissions[-1].handoff.source_revision_on_dev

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
