"""Judging a candidate model (候選模型): the recorded servability check, then the evaluation gate.

``CandidateEvaluator`` owns the order ADR-0020 §2.3 sets for both provenances: a candidate
is checked and the check recorded, and only a servable one is gated against its opponent,
which is loaded before any verdict is written. When a candidate is due, and what a run
reports, is for the callers (``shiro_mlops.tasks.handoff_evaluation`` and the Dagster runs).

- A platform training result is judged against the platform model and stored only when it
  wins; the platform model it replaced is then removed if it never served.
- A hand-off package, stored when it was submitted, is judged against the serving model.

Either is judged against the naive baseline while there is no such opponent. Verdicts
stand as ``gate_candidate`` decides.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import Engine

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.tasks.artifact import DeclaredModel
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.gate import (
    Contender,
    GateMatch,
    GateOutcome,
    GateScoring,
    evaluate_gate,
    gate_candidate,
)
from shiro_mlops.tasks.model_store import LoadedModel, model_directory_sha256
from shiro_mlops.tasks.model_versions import ModelVersions
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityReport, check_servability
from shiro_mlops.tasks.serving_state import ServingStateError


@dataclass(frozen=True)
class CheckedHandoff:
    """The check recorded of a hand-off package, and the gate's outcome.

    ``gate`` is ``None`` when the package was not gated: not servable, or it already had
    a verdict.
    """

    servability: ServabilityReport
    gate: GateOutcome | None


@dataclass(frozen=True)
class ReplacedModel:
    """The platform model a winner replaced, and whether it was removed at once."""

    sha256: str
    removed: bool
    kept_because: str | None = None
    """Why removal was left to the daily cleanup without checking: the desired state is unreadable."""


@dataclass(frozen=True)
class TrainingResultEvaluation:
    """The check recorded of a platform training result, the gate's outcome, and what was stored."""

    sha256: str
    servability: ServabilityReport
    gate: GateOutcome | None
    """``None`` when the result is not servable, so it was not gated."""
    installed: Path | None = None
    """Where the result was stored; ``None`` unless it won the gate."""
    replaced: ReplacedModel | None = None
    """The platform model the winner replaced; ``None`` when it lost or replaced none."""


class CandidateEvaluator:
    """Check and gate candidate models; open it with ``open_candidate_evaluator``."""

    def __init__(
        self,
        models: ModelVersions,
        reports: ServabilityReportStore,
        verdicts: GateVerdictStore,
        worktree_updates: WorktreeUpdateStore,
        *,
        clock: Callable[[], datetime],
        evaluate: GateScoring,
    ) -> None:
        self._models = models
        self._reports = reports
        self._verdicts = verdicts
        self._worktree_updates = worktree_updates
        self._clock = clock
        self._evaluate = evaluate

    def evaluate_training_result(
        self,
        task: TaskDefinition,
        model: DeclaredModel,
        directory: Path,
        runtime: TaskRuntime,
        *,
        as_of: datetime,
    ) -> TrainingResultEvaluation:
        """Save the result into ``directory``, check and record it, gate it, and store it if it won.

        ``directory`` is empty and the caller's: the saved artifact stays there whatever
        the verdict. The opponent is the platform model, also while a hand-off serves.
        Raises a ``ModelLoadError`` before any verdict when the platform model does not
        load; the check is recorded by then. No activation is written: the reconciler makes
        the platform model serve.
        """
        model.save(directory)
        sha256 = model_directory_sha256(directory)
        report = check_servability(directory, task, expected_sha256=sha256)
        self._record_check(task, sha256, Provenance.PLATFORM, report)
        if not report.servable:
            return TrainingResultEvaluation(sha256, report, gate=None)
        platform = self._models.load_platform(task, self._models.snapshot(task.task_id))
        match = GateMatch(
            task, Contender(sha256, model), _opponent(platform), Provenance.PLATFORM, as_of=as_of
        )
        gate = self._gate(match, runtime)
        if gate.recorded.verdict.verdict is not Verdict.PASSED:
            return TrainingResultEvaluation(sha256, report, gate)
        installed = self._store_winner(task.task_id, match.candidate)
        replaced = None if platform is None else self._remove_replaced(task.task_id, platform)
        return TrainingResultEvaluation(sha256, report, gate, installed, replaced)

    def evaluate_handoff(
        self,
        task: TaskDefinition,
        sha256: str,
        runtime: TaskRuntime,
        *,
        source_revision_on_dev: bool,
        as_of: datetime,
    ) -> CheckedHandoff:
        """Check a stored package and record it; gate it when it is servable and has no verdict yet.

        ``source_revision_on_dev`` is what the hand-off record says of the package's source
        revision; the recorded check judges the ancestry rule by it. Raises a
        ``ModelLoadError`` before any verdict when the package or the serving model does
        not load; the check is recorded by then.
        """
        verdicts = self._verdicts.for_candidate(task.task_id, sha256)
        report = self._models.check_handoff(
            task, sha256, source_revision_on_dev=source_revision_on_dev
        )
        self._record_check(task, sha256, Provenance.HANDOFF, report)
        if not report.servable or verdicts:
            return CheckedHandoff(report, None)
        return CheckedHandoff(report, self._gate_handoff(task, sha256, runtime, as_of=as_of))

    def reevaluate_handoff(
        self, task: TaskDefinition, sha256: str, runtime: TaskRuntime, *, as_of: datetime
    ) -> GateOutcome:
        """Gate a stored package against the model serving now, recording no new check.

        Raises a ``ModelLoadError`` before any verdict when either side does not load.
        """
        return self._gate_handoff(task, sha256, runtime, as_of=as_of)

    def _record_check(
        self, task: TaskDefinition, sha256: str, provenance: Provenance, report: ServabilityReport
    ) -> None:
        self._reports.record(
            task.task_id,
            sha256,
            provenance=provenance,
            stage=report.stage.value,
            violations=tuple(
                {"rule": v.rule.value, "path": v.path, "message": v.message}
                for v in report.violations
            ),
            platform_commit=self._worktree_updates.latest_commit(),
        )

    def _store_winner(self, task_id: str, winner: Contender) -> Path:
        """Store the result; its ``passed`` verdict then makes it the platform model."""
        saved = self._models.store_platform_model(task_id, winner.model)
        if saved.sha256 != winner.sha256:
            raise RuntimeError(
                f"{task_id} result stored as {saved.sha256}, not the {winner.sha256} the gate judged"
            )
        return saved.directory

    def _remove_replaced(self, task_id: str, replaced: LoadedModel) -> ReplacedModel:
        """Remove the replaced platform model if it never served and is not pinned.

        The winner is already stored, so an unreadable ``serving/<task_id>.toml`` raises
        nothing: the replaced model stays for the daily cleanup, which fails on the same
        file until it is fixed.
        """
        try:
            desired = self._models.desired_state(task_id)
        except ServingStateError as error:
            return ReplacedModel(replaced.sha256, removed=False, kept_because=str(error))
        removed = self._models.remove_replaced_platform_model(task_id, replaced.sha256, desired)
        return ReplacedModel(replaced.sha256, removed=removed)

    def _gate_handoff(
        self, task: TaskDefinition, sha256: str, runtime: TaskRuntime, *, as_of: datetime
    ) -> GateOutcome:
        candidate = self._models.load_handoff(task, sha256)
        activation = self._models.serving_activation(task.task_id)
        serving = None if activation is None else self._models.load_serving(task, activation)
        match = GateMatch(
            task,
            Contender(candidate.sha256, candidate.model),
            _opponent(serving),
            Provenance.HANDOFF,
            as_of=as_of,
        )
        return self._gate(match, runtime)

    def _gate(self, match: GateMatch, runtime: TaskRuntime) -> GateOutcome:
        return gate_candidate(
            match, runtime, self._verdicts, clock=self._clock, evaluate=self._evaluate
        )


def _opponent(loaded: LoadedModel | None) -> Contender | None:
    return None if loaded is None else Contender(loaded.sha256, loaded.model)


def open_candidate_evaluator(
    engine: Engine,
    models: ModelVersions,
    *,
    clock: Callable[[], datetime] = taiwan_now,
    evaluate: GateScoring = evaluate_gate,
) -> CandidateEvaluator:
    """The evaluator over ``models`` and the platform records in ``engine``.

    ``models`` come from the caller, so opening adopts nothing. ``clock`` stamps the gate
    verdicts only, not the servability checks; ``evaluate`` scores the gate's matches.
    """
    return CandidateEvaluator(
        models,
        ServabilityReportStore(engine),
        GateVerdictStore(engine),
        WorktreeUpdateStore(engine),
        clock=clock,
        evaluate=evaluate,
    )
