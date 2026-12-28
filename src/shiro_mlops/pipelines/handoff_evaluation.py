"""The ``handoff_evaluation`` sensor and job: hand-off packages are parsed and gated only in runs.

Every tick reads ``serving/`` and the platform records and requests one run of
``handoff_evaluation_job`` per due evaluation (``HandoffEvaluator.due``: a new
submission, a daily re-evaluation of an ``inconclusive`` verdict, or a pinned package
whose pass is stale). The run key names the evaluation, so Dagster launches each once.
The run records the servability check and the gate verdict; its timeout is Dagster's
run monitoring (GitHub #426). The sensor is on by default.
"""

from collections.abc import Callable
from datetime import datetime

from dagster import (
    Config,
    DefaultSensorStatus,
    OpExecutionContext,
    RunConfig,
    RunRequest,
    SensorEvaluationContext,
    SkipReason,
    job,
    op,
    sensor,
)
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.data.handoff_store import HandoffStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.pipelines.execution_origin import (
    WithoutTick,
    run_as_of,
    sensor_evaluation_time,
)
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO, platform_model_versions
from shiro_mlops.tasks.deployed import deployed_tasks
from shiro_mlops.tasks.handoff_evaluation import (
    EvaluationReason,
    HandoffEvaluator,
    HandoffRecords,
)
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.serving_state import load_serving_state

# SYNC(docs/reference/dagster-schedules.md): 名稱與間隔寫在 dagster-schedules.md 的交付評估一節
HANDOFF_EVALUATION_SENSOR = "handoff_evaluation"
HANDOFF_EVALUATION_JOB = "handoff_evaluation_job"
HANDOFF_EVALUATION_INTERVAL_SECONDS = 60
HANDOFF_TASK_TAG = "shiro/handoff_task_id"
HANDOFF_SHA256_TAG = "shiro/handoff_sha256"
HANDOFF_REASON_TAG = "shiro/handoff_reason"
_OP = "evaluate_handoff"


def platform_handoff_evaluator(
    engine: Engine, *, clock: Callable[[], datetime] = taiwan_now
) -> HandoffEvaluator:
    """The evaluator over the platform's model store, hand-off packages and records.

    ``clock`` stamps the verdicts its runs record.
    """
    return HandoffEvaluator(
        platform_model_versions(engine).store,
        HandoffRecords(
            handoffs=HandoffStore(engine),
            reports=ServabilityReportStore(engine),
            verdicts=GateVerdictStore(engine),
            worktree_updates=WorktreeUpdateStore(engine),
        ),
        clock=clock,
    )


class HandoffEvaluationConfig(Config):
    """Which package to evaluate, and why (an ``EvaluationReason`` value)."""

    task_id: str
    model_sha256: str
    reason: str


@op(
    name=_OP,
    required_resource_keys={TIME_SERIES_REPO},
    description=(
        "Check a hand-off package's servability and gate it against the serving model, "
        "recording both"
    ),
)
def evaluate_handoff(context: OpExecutionContext, config: HandoffEvaluationConfig) -> None:
    repository = getattr(context.resources, TIME_SERIES_REPO)
    task = deployed_tasks()[config.task_id]
    evaluated = platform_handoff_evaluator(repository.engine).evaluate(
        task,
        config.model_sha256,
        EvaluationReason(config.reason),
        TaskRuntime.from_composition_root(repository),
        as_of=run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW),
    )
    if evaluated.servability is not None:
        context.log.info(evaluated.servability.to_text())
    if evaluated.gate is not None:
        recorded = evaluated.gate.recorded
        context.log.info(
            f"verdict {recorded.id}: {recorded.verdict.verdict.value} against "
            f"{recorded.verdict.opponent_sha256 or 'the naive baseline'} "
            f"({'evaluated' if evaluated.gate.evaluated else 'kept'})"
        )


@job(
    name=HANDOFF_EVALUATION_JOB,
    description="Evaluate one hand-off package: servability check, then the evaluation gate",
)
def handoff_evaluation_job() -> None:
    evaluate_handoff()


@sensor(
    name=HANDOFF_EVALUATION_SENSOR,
    job=handoff_evaluation_job,
    minimum_interval_seconds=HANDOFF_EVALUATION_INTERVAL_SECONDS,
    default_status=DefaultSensorStatus.RUNNING,
    required_resource_keys={TIME_SERIES_REPO},
    description=(
        "Request an evaluation run for each new hand-off submission, each inconclusive "
        "verdict once a day, and each pinned package whose pass is stale"
    ),
)
def handoff_evaluation(context: SensorEvaluationContext) -> list[RunRequest] | SkipReason:
    engine = getattr(context.resources, TIME_SERIES_REPO).engine
    tasks = deployed_tasks()
    states = {task_id: load_serving_state(settings.serving_dir, task_id) for task_id in tasks}
    due = platform_handoff_evaluator(engine).due(
        tasks, states, today=sensor_evaluation_time().date()
    )
    if not due:
        return SkipReason("No hand-off package is due for evaluation")
    return [
        RunRequest(
            run_key=evaluation.run_key,
            run_config=RunConfig(
                ops={
                    _OP: HandoffEvaluationConfig(
                        task_id=evaluation.task_id,
                        model_sha256=evaluation.model_sha256,
                        reason=evaluation.reason.value,
                    )
                }
            ),
            tags={
                HANDOFF_TASK_TAG: evaluation.task_id,
                HANDOFF_SHA256_TAG: evaluation.model_sha256,
                HANDOFF_REASON_TAG: evaluation.reason.value,
            },
        )
        for evaluation in due
    ]
