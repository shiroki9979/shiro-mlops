"""The ``handoff_evaluation`` sensor and job: hand-off packages are parsed and gated only in runs.

Every tick reads ``serving/`` and the platform records and requests one run of
``handoff_evaluation_job`` per due evaluation (``HandoffEvaluator.due``: a new
submission, a daily re-evaluation of an ``inconclusive`` verdict, or a pinned package
whose pass is stale). The run key names the evaluation, so Dagster launches each once.
The run records the servability check and the gate verdict; its timeout is Dagster's
run monitoring (GitHub #426). The sensor is on by default.

Where this stack imports raw responses, the run imports first. A package is never gated on data
a source may be missing from, because ``failed`` is final (ADR-0021 §2.5): its verdict is then
``inconclusive`` and the sensor finds it due again the next day.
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

from shiro_mlops.contracts.declaration import Declaration
from shiro_mlops.contracts.output_contracts import Score, get_output_contract
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.handoff_store import HandoffStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.ml_tasks.candidate_evaluation import open_candidate_evaluator
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_tasks
from shiro_mlops.ml_tasks.gate import (
    Contender,
    ContenderScore,
    GateEvaluation,
    GateMatch,
    GateScoring,
    evaluate_gate,
)
from shiro_mlops.ml_tasks.handoff_evaluation import (
    EvaluationReason,
    HandoffEvaluator,
    HandoffRecords,
)
from shiro_mlops.ml_tasks.ingested_sources import (
    SERIES_SOURCES,
    sources_of_models,
    sources_of_task,
)
from shiro_mlops.ml_tasks.runner import TaskRuntime
from shiro_mlops.pipelines.execution_origin import (
    WithoutTick,
    run_as_of,
    sensor_evaluation_time,
)
from shiro_mlops.pipelines.run_start_import import import_before_reading, import_metadata
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO, platform_model_versions
from shiro_mlops.raw_import.run_start import RunStartImport

# SYNC(docs/reference/dagster-schedules.md): 名稱與間隔寫在 dagster-schedules.md 的交付評估一節
HANDOFF_EVALUATION_SENSOR = "handoff_evaluation"
HANDOFF_EVALUATION_JOB = "handoff_evaluation_job"
HANDOFF_EVALUATION_INTERVAL_SECONDS = 60
HANDOFF_TASK_TAG = "shiro/handoff_task_id"
HANDOFF_SHA256_TAG = "shiro/handoff_sha256"
HANDOFF_REASON_TAG = "shiro/handoff_reason"
_OP = "evaluate_handoff"


def platform_handoff_evaluator(
    engine: Engine,
    *,
    clock: Callable[[], datetime] = taiwan_now,
    evaluate: GateScoring = evaluate_gate,
) -> HandoffEvaluator:
    """The evaluator over the platform's model versions, hand-off packages and records.

    ``clock`` stamps the verdicts its runs record; ``evaluate`` scores the gate's matches.
    """
    models = platform_model_versions(engine)
    return HandoffEvaluator(
        models,
        open_candidate_evaluator(engine, models, clock=clock, evaluate=evaluate),
        HandoffRecords(
            handoffs=HandoffStore(engine),
            reports=ServabilityReportStore(engine),
            verdicts=GateVerdictStore(engine),
        ),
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
    as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
    imported = import_before_reading(
        context,
        repository,
        reads=_sources_read(
            task,
            platform_model_versions(repository.engine).handoff_declaration(
                task.task_id, config.model_sha256
            ),
        ),
        full_comparison_as_of=as_of,
    )
    context.add_output_metadata(import_metadata(imported))
    evaluator = (
        platform_handoff_evaluator(repository.engine)
        if imported is None
        else platform_handoff_evaluator(
            repository.engine, evaluate=_inconclusive_unless_verified(imported)
        )
    )
    evaluated = evaluator.evaluate(
        task,
        config.model_sha256,
        EvaluationReason(config.reason),
        TaskRuntime.from_composition_root(repository),
        as_of=as_of,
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


def _sources_read(task: TaskDefinition, declared: Declaration | None) -> tuple[str, ...]:
    """The task's sources and the package's own; its servability check judges what it declares."""
    if declared is None or declared.inputs.series.name not in SERIES_SOURCES:
        return sources_of_task(task)
    return tuple(dict.fromkeys([*sources_of_task(task), *sources_of_models([declared])]))


def _inconclusive_unless_verified(imported: RunStartImport) -> GateScoring:
    """Score a match only when the import verified every source its two models read."""

    def evaluate(match: GateMatch, runtime: TaskRuntime) -> GateEvaluation:
        sides = [match.candidate] if match.opponent is None else [match.candidate, match.opponent]
        unverified = imported.unverified(
            sources_of_models(side.model.declaration for side in sides)
        )
        if not unverified:
            return evaluate_gate(match, runtime)
        return _not_scored(
            match,
            "the raw-response import did not verify every source the models read: "
            + "; ".join(str(source) for source in unverified),
        )

    return evaluate


def _not_scored(match: GateMatch, reason: str) -> GateEvaluation:
    """An ``inconclusive`` evaluation of no origin, as of a window that holds none."""
    contract = get_output_contract(match.task.output_contract)

    def side(contender: Contender) -> ContenderScore:
        return ContenderScore(contender.sha256, Score(None), admitted_origins=0, rejected=())

    return GateEvaluation(
        verdict=Verdict.INCONCLUSIVE,
        reason=reason,
        provenance=match.provenance,
        core_metric=contract.core_metric,
        scorer_version=contract.scorer_version,
        tolerance=None,
        window_start=None,
        window_end=None,
        origins=0,
        candidate=side(match.candidate),
        opponent=None if match.opponent is None else side(match.opponent),
        naive=Score(None),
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
    due = platform_handoff_evaluator(engine).due(tasks, today=sensor_evaluation_time().date())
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
