"""Cold-start stage of one ML task and what its schedules do about it (#288, #569).

The stage answers one question: does the task have a serving model? The platform records
(activations and gate verdicts) and the model store, read as one snapshot
(``ModelVersions.snapshot``), answer it before the minimum accumulation is asked, so a task
that serves never falls back to accumulating. Dagster's event log is not read: a
materialization says that training finished, not that its result won the gate or serves.

Only the presence of the serving model's directory counts: no model is loaded, no hash
compared and no servability check made. The one failure is a serving model that is not
stored; every other stage without a serving model is a normal wait.

Schedules take their decision and skip reason from here, each from the inputs its own run
needs: training from the minimum accumulation alone, issuing from the snapshot alone. The
stage names are those of docs/reference/dagster-schedules.md §1.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from dagster import RunRequest, SkipReason

from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.ml_tasks.accumulation import AccumulationOutcome, TrainingLoadReadiness
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.model_versions import ModelVersions
from shiro_mlops.ml_tasks.runner import TaskRuntime, check_training_readiness
from shiro_mlops.ml_tasks.task_model_versions import TaskModelVersions
from shiro_mlops.pipelines.task_names import TaskPipelineNames

# SYNC(docs/how-to/recover-training-after-load-cold-start.md): 還原現役模型的步驟在該指南第 7 節
RESTORE_MODEL_GUIDE = "docs/how-to/recover-training-after-load-cold-start.md section 7"


class ColdStartStage(Enum):
    """Where one task stands, in the order they are judged; the first that applies holds."""

    SERVING = auto()
    SERVING_MODEL_NOT_STORED = auto()
    AWAITING_ACTIVATION = auto()
    BLOCKED_BY_LEGACY_ROWS = auto()
    ACCUMULATING = auto()
    AWAITING_GATE_WINNER = auto()
    AWAITING_FIRST_TRAINING = auto()


@dataclass(frozen=True)
class ColdStart:
    """A task's cold-start stage and the reason it is there."""

    stage: ColdStartStage
    reason: str


@dataclass(frozen=True)
class ScheduleDecision:
    """One schedule tick's decision: request a run, or skip for ``skip_reason``."""

    skip_reason: str | None = None

    @property
    def runs(self) -> bool:
        return self.skip_reason is None

    def run_or_skip(self, request: RunRequest | SkipReason) -> RunRequest | SkipReason:
        """The tick's result: ``request`` when the schedule runs, else the skip reason."""
        if self.skip_reason is not None:
            return SkipReason(self.skip_reason)
        return request


def read_cold_start(
    task_id: str, *, readiness: TrainingLoadReadiness, models: ModelVersions
) -> ColdStart:
    """The task's stage from one snapshot of its model versions and its minimum accumulation."""
    versions = models.snapshot(task_id)
    decided = _recorded_model_stage(versions, models)
    if decided is not None:
        return decided
    match readiness.outcome:
        case AccumulationOutcome.BLOCKED_BY_LEGACY_ROWS:
            return ColdStart(ColdStartStage.BLOCKED_BY_LEGACY_ROWS, readiness.reason)
        case AccumulationOutcome.BELOW_MINIMUM_ACCUMULATION:
            return ColdStart(ColdStartStage.ACCUMULATING, readiness.reason)
        case AccumulationOutcome.MINIMUM_ACCUMULATION_REACHED:
            return _awaiting_winner_stage(versions) or ColdStart(
                ColdStartStage.AWAITING_FIRST_TRAINING,
                f"{readiness.reason} No platform training result has a gate verdict yet; the "
                f"next {TaskPipelineNames(task_id).training_job} run produces the first candidate.",
            )


def read_issuing_decision(task_id: str, *, models: ModelVersions) -> ScheduleDecision:
    """Issue while the serving model is stored; otherwise skip for the stage's reason.

    The load table is never read, so a task whose training result lost the gate and whose
    minimum accumulation is unmet skips for the lost gate, while its stage is an
    accumulation stage.
    """
    versions = models.snapshot(task_id)
    decided = _recorded_model_stage(versions, models) or _awaiting_winner_stage(versions)
    if decided is None:
        return ScheduleDecision(
            f"No platform training result of {task_id} has a gate verdict yet, and no model serves."
        )
    if decided.stage is ColdStartStage.SERVING:
        return ScheduleDecision()
    return ScheduleDecision(decided.reason)


def read_training_decision(task: TaskDefinition, *, runtime: TaskRuntime) -> ScheduleDecision:
    """Read only the minimum accumulation, so unreadable records or models never stop training."""
    readiness = check_training_readiness(task, runtime)
    return ScheduleDecision(None if readiness.ready else readiness.reason)


def _recorded_model_stage(versions: TaskModelVersions, models: ModelVersions) -> ColdStart | None:
    """The stage of a task whose records name a serving or a platform model; ``None`` when neither."""
    if versions.serving is not None:
        return _serving_model_stage(versions, versions.serving, models)
    if versions.platform is not None:
        return ColdStart(
            ColdStartStage.AWAITING_ACTIVATION,
            f"Platform model {versions.platform.sha256} won the gate and has not served yet; "
            "the next reconciliation decides whether it does (see the "
            f"'{versions.task_id} desired state' line of the smoke check).",
        )
    return None


def _serving_model_stage(
    versions: TaskModelVersions, serving: RecordedActivation, models: ModelVersions
) -> ColdStart:
    sha256, provenance = serving.model_sha256, serving.activation.provenance
    directory = models.directory(versions.task_id, sha256, provenance)
    if versions.serving_is_stored:
        return ColdStart(
            ColdStartStage.SERVING,
            f"{provenance.value} model {sha256} serves by activation {serving.id} and is "
            f"stored in {directory}.",
        )
    return ColdStart(
        ColdStartStage.SERVING_MODEL_NOT_STORED,
        f"The serving model {sha256} is not stored: {directory} does not exist. Restore the "
        "directory of the same SHA-256 there, or pin a model that served before in "
        f"serving/{versions.task_id}.toml ({len(versions.rollback_sha256s)} still stored); "
        f"see {RESTORE_MODEL_GUIDE}.",
    )


def _awaiting_winner_stage(versions: TaskModelVersions) -> ColdStart | None:
    """Awaiting a winner, when platform training has a verdict; hand-off verdicts do not count."""
    latest = next(
        (
            recorded.verdict
            for recorded in reversed(versions.verdicts)
            if recorded.verdict.candidate_provenance is Provenance.PLATFORM
        ),
        None,
    )
    if latest is None:
        return None
    return ColdStart(
        ColdStartStage.AWAITING_GATE_WINNER,
        "No training result has won the gate yet. The latest was "
        f"{latest.verdict.value} at {latest.evaluated_at.isoformat()}: {latest.report['reason']}; "
        f"the next {TaskPipelineNames(versions.task_id).training_job} run produces another "
        "candidate.",
    )
