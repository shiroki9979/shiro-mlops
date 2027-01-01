"""Asset factory: Dagster assets, jobs, and schedules generated per ML task (ADR-0009).

Each task definition with a ``[training]`` table yields ``{task_id}__features`` ->
``{task_id}__model`` -> ``{task_id}__monitoring``, a training job and a monitoring
job, and their schedules in Asia/Taipei time. A task without ``[training]`` serves
only pinned models and yields the monitoring asset, job and schedule alone: monitoring
replays the serving model and reads the platform records, never the training result.
A task whose ``[downstream] issued_forecast`` is true also yields
``{task_id}__issued_forecast`` and ``{task_id}__forecast_track_record``, each
with its own job and schedule; those assets are not downstream of training, so
a training job never issues or compiles.
Ingestion assets stay source-centric and shared: a task's jobs never run them, and its
assets neither call an external data source nor read the Taipower snapshot tables. Where
this stack imports raw responses, the first of a task's assets to execute in a run first
imports every source from S3, which writes the ingestion tables
(``shiro_mlops.pipelines.run_start_import``). The model asset trains through the runner
and leaves judging, storing and replacing models to ``CandidateEvaluator``; task types
never see Dagster (tests/unit/test_task_type_import_boundary.py).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypedDict

import pandas as pd
from dagster import (
    AssetExecutionContext,
    AssetIn,
    AssetKey,
    AssetsDefinition,
    AssetSelection,
    DagsterInstance,
    Failure,
    MetadataValue,
    Output,
    RunRequest,
    ScheduleDefinition,
    ScheduleEvaluationContext,
    SkipReason,
    asset,
    define_asset_job,
    schedule,
)
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.data.forecast_track_record import ForecastTrackRecordStore
from shiro_mlops.data.gate_verdict_store import (
    GateVerdictStore,
    RecordedGateVerdict,
)
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.ml_tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.ml_tasks.artifact import platform_artifact
from shiro_mlops.ml_tasks.candidate_evaluation import (
    ReplacedModel,
    TrainingResultEvaluation,
    open_candidate_evaluator,
)
from shiro_mlops.ml_tasks.definition import HOURLY_ACTUAL_LOAD_TARGET, TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_tasks
from shiro_mlops.ml_tasks.ingested_sources import sources_of_task
from shiro_mlops.ml_tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.ml_tasks.monitoring import PlatformRecords, monitor_serving, publish_report
from shiro_mlops.ml_tasks.runner import (
    TaskNotReady,
    TaskRuntime,
    fit_task,
    load_training_data,
    training_data_from_table,
    training_table,
)
from shiro_mlops.pipelines.cold_start import read_training_decision
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of, tick_run_request
from shiro_mlops.pipelines.run_start_import import (
    import_before_reading,
    import_metadata,
    import_state_metadata,
)
from shiro_mlops.pipelines.schedules import CWA_OBSERVATION_ASSET, HOURLY_ACTUAL_LOAD_ASSET
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.tracking import log_training_run
from shiro_mlops.raw_import.run_start import RunStartImport
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    SourceImportRecord,
    read_import_records,
)

TIME_SERIES_REPO = "time_series_repo"
# 目標序列來源對應其推算資產，僅供 lineage；訓練只讀該資產寫入的資料表。
TARGET_SOURCE_ASSETS = {HOURLY_ACTUAL_LOAD_TARGET: HOURLY_ACTUAL_LOAD_ASSET}
# MLflow 不可用時訓練仍保存模型，run 以此標示未被追蹤。
UNTRACKED_RUN_ID = "local_run"
# `{task}__model` materialization metadata：模型版本識別與 MLflow 版本附註（後者可為空）。
MODEL_SHA256_METADATA = "model_sha256"
MLFLOW_MODEL_VERSION_METADATA = "mlflow_model_version"
GATE_VERDICT_METADATA = "gate_verdict"


@dataclass(frozen=True)
class TaskPipeline:
    """Everything the factory generates for one task."""

    names: TaskPipelineNames
    assets: tuple[AssetsDefinition, ...]
    # define_asset_job 的回傳型別未由 dagster 公開匯出。
    jobs: tuple[Any, ...]
    schedules: tuple[ScheduleDefinition, ...]


def build_task_pipelines(tasks: Mapping[str, TaskDefinition]) -> tuple[TaskPipeline, ...]:
    """One pipeline per task definition, in task id order."""
    return tuple(build_task_pipeline(tasks, task_id) for task_id in sorted(tasks))


def build_task_pipeline(tasks: Mapping[str, TaskDefinition], task_id: str) -> TaskPipeline:
    """Generate one task's assets, jobs, and schedules from its validated definition."""
    names = TaskPipelineNames(task_id)
    task = tasks[task_id]
    monitoring_job = define_asset_job(
        name=names.monitoring_job,
        selection=AssetSelection.assets(names.monitoring),
        description=f"Replay the model {task_id} serves and report on it and the platform records",
    )
    if task.training is None:
        return _with_issuing(
            TaskPipeline(
                names=names,
                assets=(_monitoring_asset(names, task),),
                jobs=(monitoring_job,),
                schedules=(_monitoring_schedule(names, monitoring_job, task),),
            ),
            task,
        )

    # downstream() 讓只掛在特定任務的資產（如 Feast 匯出）隨該任務訓練，不需另列。
    training_job = define_asset_job(
        name=names.training_job,
        selection=AssetSelection.assets(names.features).downstream(),
        description=f"Read {task_id} training data, train, and report on the serving model",
    )
    return _with_issuing(
        TaskPipeline(
            names=names,
            assets=(
                _features_asset(names, task),
                _model_asset(names, task),
                _monitoring_asset(names, task),
            ),
            jobs=(training_job, monitoring_job),
            schedules=(
                _training_schedule(names, training_job, task.training.schedule, task),
                _monitoring_schedule(names, monitoring_job, task),
            ),
        ),
        task,
    )


def _with_issuing(pipeline: TaskPipeline, task: TaskDefinition) -> TaskPipeline:
    """Append issuing and track-record assets, jobs and schedules when the definition opts in."""
    if not task.downstream.issued_forecast:
        return pipeline
    # WHY-NOT(build_forecast_track_record_pipeline): that module imports this one; a
    # module-level import would cycle.
    from shiro_mlops.pipelines.forecast_track_record import build_forecast_track_record_pipeline

    # WHY-NOT(build_issued_forecast_pipeline): that module imports this one; a
    # module-level import would cycle.
    from shiro_mlops.pipelines.issued_forecast import build_issued_forecast_pipeline

    issuing_asset, issuing_job, issuing_schedule = build_issued_forecast_pipeline(task)
    track_record_asset, track_record_job, track_record_schedule = (
        build_forecast_track_record_pipeline(task)
    )
    return TaskPipeline(
        names=pipeline.names,
        assets=(*pipeline.assets, issuing_asset, track_record_asset),
        jobs=(*pipeline.jobs, issuing_job, track_record_job),
        schedules=(*pipeline.schedules, issuing_schedule, track_record_schedule),
    )


# --- Assets --------------------------------------------------------------------------------


def _features_asset(names: TaskPipelineNames, task: TaskDefinition) -> AssetsDefinition:
    @asset(
        name=names.features,
        group_name=names.task_id,
        description="Target history with observed weather, read once the minimum accumulation is met",
        required_resource_keys={TIME_SERIES_REPO},
        deps=[AssetKey(TARGET_SOURCE_ASSETS[task.target]), AssetKey(CWA_OBSERVATION_ASSET)],
    )
    def features(context: AssetExecutionContext) -> Output[pd.DataFrame]:
        """Read and gate training data once; the model asset trains from this table."""
        as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
        imported = _imported_for_training(context, task, as_of)
        try:
            data = load_training_data(task, _runtime(context), as_of=as_of)
        except TaskNotReady as error:
            raise _not_ready_failure(error.readiness, imported) from error
        table = training_table(data)
        return Output(
            table,
            metadata={
                "rows": MetadataValue.int(len(table)),
                "validation_start": MetadataValue.text(data.validation_start.isoformat()),
                **import_metadata(imported),
            },
        )

    return features


class TrainedModelRecord(TypedDict):
    """Model asset value; the IO manager stores it as JSON, so it loads back as a plain dict.

    Asset signatures keep ``dict``: Dagster type-checks annotations with ``isinstance``,
    which ``TypedDict`` does not support.
    """

    task_id: str
    metrics: dict[str, float]
    run_id: str | None
    model_version: str | None
    model_path: str | None
    """Where the result was installed; ``None`` unless it won the gate."""
    training_rows: int
    gate_verdict: str


def _model_asset(names: TaskPipelineNames, task: TaskDefinition) -> AssetsDefinition:
    @asset(
        name=names.model,
        group_name=names.task_id,
        description=(
            "Train through the runner, check the result is servable, and store it as the "
            "platform model only if it wins the evaluation gate; track it in MLflow"
        ),
        ins={"features": AssetIn(key=AssetKey(names.features))},
        required_resource_keys={TIME_SERIES_REPO},
    )
    def model(context: AssetExecutionContext, features: pd.DataFrame) -> Output[dict[str, Any]]:
        as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
        imported = (
            None
            if _runs_in_this_run(context, names.features)
            else _imported_for_training(context, task, as_of)
        )
        data = training_data_from_table(task, features)
        trained = fit_task(task, data)
        metrics = {name: float(value) for name, value in trained.metrics.items()}
        engine = getattr(context.resources, TIME_SERIES_REPO).engine
        candidate = platform_artifact(
            task,
            trained.model,
            data,
            as_of=as_of,
            commit=WorktreeUpdateStore(engine).latest_commit(),
        )
        with TemporaryDirectory(prefix=f"{task.task_id}-candidate-") as staging:
            directory = Path(staging)
            evaluator = open_candidate_evaluator(engine, platform_model_versions(engine))
            evaluated = evaluator.evaluate_training_result(
                task, candidate, directory, _runtime(context), as_of=as_of
            )
            if evaluated.gate is None:
                raise _not_servable_failure(task, evaluated, imported)
            recorded = evaluated.gate.recorded
            _log_replaced(context, task.task_id, evaluated.replaced)
            run_id, model_version = _track(context, task, metrics, recorded, directory)
        return Output(
            value=dict(
                TrainedModelRecord(
                    task_id=task.task_id,
                    metrics=metrics,
                    run_id=run_id,
                    model_version=model_version,
                    model_path=None if evaluated.installed is None else str(evaluated.installed),
                    training_rows=len(features),
                    gate_verdict=recorded.verdict.verdict.value,
                )
            ),
            metadata={
                **{name: MetadataValue.float(value) for name, value in metrics.items()},
                MODEL_SHA256_METADATA: MetadataValue.text(evaluated.sha256),
                MLFLOW_MODEL_VERSION_METADATA: (
                    MetadataValue.null()
                    if model_version is None
                    else MetadataValue.text(model_version)
                ),
                **_gate_metadata(recorded),
                **import_metadata(imported),
            },
        )

    return model


def platform_model_versions(engine: Engine) -> ModelVersions:
    """The model versions on ``DATA_DIR/models`` and ``DATA_DIR/handoffs``, after adopting models of the earlier layout.

    Every Dagster reader and writer of models opens them here, so the first one
    after the upgrade adopts each deployed task's model (``ModelVersions.adopt_existing``);
    later calls find nothing to adopt. The API mounts the models read-only and never
    adopts.
    """
    models = _open_without_adopting(engine)
    for task_id in sorted(deployed_tasks()):
        models.adopt_existing(task_id)
    return models


def _open_without_adopting(engine: Engine) -> ModelVersions:
    """The same model versions for a caller that asks only for a desired state; touches no database."""
    return open_model_versions(
        engine,
        models_root=settings.models_dir,
        handoffs_root=settings.handoffs_dir,
        serving_dir=settings.serving_dir,
    )


def _not_servable_failure(
    task: TaskDefinition, evaluated: TrainingResultEvaluation, imported: RunStartImport | None
) -> Failure:
    """Translate a result the servability check refused into a Dagster Failure carrying the report."""
    report = evaluated.servability
    return Failure(
        description=f"{task.task_id} training result is not servable:\n{report.to_text()}",
        metadata={
            MODEL_SHA256_METADATA: MetadataValue.text(evaluated.sha256),
            "servability_rules": MetadataValue.text(", ".join(rule.value for rule in report.rules)),
            **import_metadata(imported),
        },
    )


def _log_replaced(
    context: AssetExecutionContext, task_id: str, replaced: ReplacedModel | None
) -> None:
    if replaced is None:
        return
    if replaced.removed:
        context.log.info(
            "%s: removed the replaced platform model %s, which never served",
            task_id,
            replaced.sha256,
        )
    elif replaced.kept_because is not None:
        context.log.warning(
            "%s: kept the replaced platform model %s for platform_model_cleanup_job: %s",
            task_id,
            replaced.sha256,
            replaced.kept_because,
        )


def _gate_metadata(recorded: RecordedGateVerdict) -> dict[str, MetadataValue]:
    """The verdict, both sides' and the naive baseline's core metrics, and the window."""
    verdict = recorded.verdict
    return {
        GATE_VERDICT_METADATA: MetadataValue.text(verdict.verdict.value),
        "gate_verdict_id": MetadataValue.int(recorded.id),
        "gate_reason": MetadataValue.text(str(verdict.report.get("reason", ""))),
        "gate_opponent_sha256": _optional_text(verdict.opponent_sha256),
        "gate_core_metric": MetadataValue.text(verdict.core_metric),
        "gate_candidate_core_metric": _optional_float(verdict.candidate_core_metric),
        "gate_opponent_core_metric": _optional_float(verdict.opponent_core_metric),
        "gate_naive_core_metric": _optional_float(verdict.naive_core_metric),
        "gate_window_start": _optional_text(
            None if verdict.window_start is None else verdict.window_start.isoformat()
        ),
        "gate_window_end": _optional_text(
            None if verdict.window_end is None else verdict.window_end.isoformat()
        ),
    }


def _optional_text(value: str | None) -> MetadataValue:
    return MetadataValue.null() if value is None else MetadataValue.text(value)


def _optional_float(value: float | None) -> MetadataValue:
    return MetadataValue.null() if value is None else MetadataValue.float(value)


@dataclass(frozen=True)
class RecordedModel:
    """What the latest ``{task_id}__model`` materialization recorded about the model it saved."""

    sha256: str | None
    mlflow_model_version: str | None


def latest_recorded_model(instance: DagsterInstance, task_id: str) -> RecordedModel | None:
    """Read the metadata the model asset wrote; ``None`` until the task has trained once.

    Missing, null or empty entries read as ``None``.
    """
    event = instance.get_latest_materialization_event(AssetKey(TaskPipelineNames(task_id).model))
    materialization = event.asset_materialization if event is not None else None
    if materialization is None:
        return None
    metadata = materialization.metadata
    return RecordedModel(
        sha256=_text_metadata(metadata.get(MODEL_SHA256_METADATA)),
        mlflow_model_version=_text_metadata(metadata.get(MLFLOW_MODEL_VERSION_METADATA)),
    )


def _text_metadata(entry: MetadataValue | None) -> str | None:
    if entry is None or not isinstance(entry.value, str) or not entry.value:
        return None
    return entry.value


def _monitoring_asset(names: TaskPipelineNames, task: TaskDefinition) -> AssetsDefinition:
    deps = [AssetKey(TARGET_SOURCE_ASSETS[task.target])]
    if task.training is not None:
        deps.append(AssetKey(names.model))

    @asset(
        name=names.monitoring,
        group_name=names.task_id,
        description=(
            "Replay the serving model with the output contract's scorer and health rule, evaluate "
            "the platform model while pinned, and publish the report for the API"
        ),
        required_resource_keys={TIME_SERIES_REPO},
        deps=deps,
    )
    def monitoring(context: AssetExecutionContext) -> dict[str, Any]:
        engine = getattr(context.resources, TIME_SERIES_REPO).engine
        as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
        import_records, import_outcome = _imported_for_report(context, names, task, as_of)
        records = _platform_records(engine, task)
        report = monitor_serving(
            task,
            _runtime(context),
            records.models.desired_state(task.task_id),
            records,
            as_of=as_of,
            import_records=import_records,
            import_outcome=import_outcome,
        )
        for warning in report.warnings:
            context.log.warning("%s %s: %s", names.task_id, warning.source, warning.detail)
        payload = report.to_payload()
        publish_report(settings.monitoring_dir, payload)
        return payload

    return monitoring


def _imported_for_report(
    context: AssetExecutionContext, names: TaskPipelineNames, task: TaskDefinition, as_of: datetime
) -> tuple[Mapping[str, SourceImportRecord] | None, AttemptOutcome | None]:
    """Every source's import state for the report, and how the import made here for it ended.

    A run that trains imports once, before its features or, without them, its model, so its
    monitoring makes none and lists the states as they stand. Both are ``None`` where this stack
    does not import.
    """
    repository = getattr(context.resources, TIME_SERIES_REPO)
    already_imported = any(
        _runs_in_this_run(context, asset_name) for asset_name in (names.features, names.model)
    )
    if settings.raw_import_enabled and already_imported:
        records = read_import_records(repository.engine)
        context.add_output_metadata(import_state_metadata(records))
        return records, None
    imported = import_before_reading(
        context, repository, reads=sources_of_task(task), full_comparison_as_of=as_of
    )
    if imported is None:
        return None, None
    context.add_output_metadata(import_metadata(imported))
    return imported.records, imported.outcome


def _runs_in_this_run(context: AssetExecutionContext, asset_name: str) -> bool:
    """Whether the run executes the asset, not merely its job: a run may select or resume a part."""
    selected = context.job_def.asset_layer.executable_asset_keys
    steps = context.run.step_keys_to_execute
    return AssetKey(asset_name) in selected and (steps is None or asset_name in steps)


def _platform_records(engine: Engine, task: TaskDefinition) -> PlatformRecords:
    return PlatformRecords(
        models=platform_model_versions(engine),
        verdicts=GateVerdictStore(engine),
        loads=ModelLoadStore(engine),
        servability=ServabilityReportStore(engine),
        track_record=ForecastTrackRecordStore(engine) if task.downstream.issued_forecast else None,
    )


def _track(
    context: AssetExecutionContext,
    task: TaskDefinition,
    metrics: dict[str, float],
    recorded: RecordedGateVerdict,
    model_dir: Path,
) -> tuple[str, str | None]:
    """MLflow outages must not discard a trained model; the gap is logged and marked."""
    verdict = recorded.verdict
    gate_metrics = {
        f"gate_{side}_{verdict.core_metric}": value
        for side, value in (
            ("candidate", verdict.candidate_core_metric),
            ("opponent", verdict.opponent_core_metric),
            ("naive", verdict.naive_core_metric),
        )
        if value is not None
    }
    gate_tags = {
        GATE_VERDICT_METADATA: verdict.verdict.value,
        "gate_verdict_id": str(recorded.id),
        "gate_window_start": ""
        if verdict.window_start is None
        else verdict.window_start.isoformat(),
        "gate_window_end": "" if verdict.window_end is None else verdict.window_end.isoformat(),
    }
    try:
        tracked = log_training_run(task, {**metrics, **gate_metrics}, model_dir, tags=gate_tags)
    except Exception as error:  # MLflow 任何失敗都不應讓已保存的模型失效
        context.log.warning(f"MLflow tracking skipped for {task.task_id}: {error}")
        return UNTRACKED_RUN_ID, None
    return tracked.run_id, tracked.model_version


# --- Schedules -----------------------------------------------------------------------------


def _training_schedule(
    names: TaskPipelineNames, job: Any, cron: str, task: TaskDefinition
) -> ScheduleDefinition:
    @schedule(
        name=names.training_schedule,
        job=job,
        cron_schedule=cron,
        execution_timezone=TAIWAN_TZ,
        description=(
            f"Retrain {names.task_id} once its minimum accumulation is met, unless "
            f"serving/{names.task_id}.toml turns auto_train off"
        ),
        required_resource_keys={TIME_SERIES_REPO},
    )
    def training_schedule(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
        engine = getattr(context.resources, TIME_SERIES_REPO).engine
        if not _open_without_adopting(engine).desired_state(names.task_id).auto_train:
            return SkipReason(
                f"auto_train = false in serving/{names.task_id}.toml; scheduled training is "
                f"off, and a manual {names.training_job} run still trains."
            )
        decision = read_training_decision(task, runtime=_runtime(context))
        return decision.run_or_skip(tick_run_request(context))

    return training_schedule


def _monitoring_schedule(
    names: TaskPipelineNames, job: Any, task: TaskDefinition
) -> ScheduleDefinition:
    @schedule(
        name=names.monitoring_schedule,
        job=job,
        cron_schedule=task.schedule.monitoring,
        execution_timezone=TAIWAN_TZ,
        description=(
            f"Report on the model {names.task_id} serves and on its platform records; "
            "before the first activation the report evaluates nothing"
        ),
    )
    def monitoring_schedule(context: ScheduleEvaluationContext) -> RunRequest:
        return tick_run_request(context)

    return monitoring_schedule


# --- Shared helpers ------------------------------------------------------------------------


def _runtime(context: AssetExecutionContext | ScheduleEvaluationContext) -> TaskRuntime:
    return TaskRuntime.from_composition_root(getattr(context.resources, TIME_SERIES_REPO))


def _imported_for_training(
    context: AssetExecutionContext, task: TaskDefinition, as_of: datetime
) -> RunStartImport | None:
    """Import before training or judging; a ``Failure`` when a source the task reads is unverified."""
    imported = import_before_reading(
        context,
        getattr(context.resources, TIME_SERIES_REPO),
        reads=sources_of_task(task),
        full_comparison_as_of=as_of,
    )
    if imported is not None and imported.unverified():
        raise _unverified_failure(task, imported)
    return imported


def _unverified_failure(task: TaskDefinition, imported: RunStartImport) -> Failure:
    """Training never runs on data that may be missing; the next schedule tick tries again."""
    sources = "; ".join(str(source) for source in imported.unverified())
    return Failure(
        description=(
            f"{task.task_id} is not trained: the raw-response import did not verify every "
            f"source it reads. {sources}"
        ),
        metadata=import_metadata(imported),
    )


def _not_ready_failure(
    readiness: TrainingLoadReadiness, imported: RunStartImport | None
) -> Failure:
    """Translate the runner's domain error into a Dagster Failure carrying the gap."""
    return Failure(
        description=readiness.reason,
        metadata={
            "valid_hours": MetadataValue.int(readiness.valid_hours),
            "required_hours": MetadataValue.int(readiness.required_hours),
            "legacy_rows": MetadataValue.int(readiness.legacy_rows),
            **import_metadata(imported),
        },
    )
