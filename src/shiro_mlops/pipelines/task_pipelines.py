"""Asset factory: Dagster assets, jobs, and schedules generated per ML task (ADR-0009).

Each task definition with a ``[training]`` table yields ``{task_id}__features`` ->
``{task_id}__model`` -> ``{task_id}__monitoring``, a training job and a monitoring
job, and their schedules in Asia/Taipei time. A task without ``[training]`` yields
none of them: monitoring reads the metrics the model asset recorded. Ingestion assets stay source-centric and shared,
so no task ever triggers an external API or reads snapshot tables. Assets only
talk to the runner; task types never see Dagster
(tests/unit/test_task_type_import_boundary.py).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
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

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.pipelines.cold_start import read_cold_start, read_training_decision
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of, tick_run_request
from shiro_mlops.pipelines.schedules import CWA_OBSERVATION_ASSET, HOURLY_ACTUAL_LOAD_ASSET
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.tracking import log_training_run
from shiro_mlops.tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.tasks.artifact import platform_artifact
from shiro_mlops.tasks.definition import HOURLY_ACTUAL_LOAD_TARGET, TaskDefinition, require_training
from shiro_mlops.tasks.model_store import save_model
from shiro_mlops.tasks.runner import (
    MonitoringReport,
    TaskNotReady,
    TaskRuntime,
    fit_task,
    load_training_data,
    monitor_task,
    training_data_from_table,
    training_table,
)
from shiro_mlops.tasks.types import DECLARED_TASK_TYPES
from shiro_mlops.tasks.types.base import TaskModel, TrainingData

TIME_SERIES_REPO = "time_series_repo"
# 目標序列來源對應其推算資產，僅供 lineage；訓練只讀該資產寫入的資料表。
TARGET_SOURCE_ASSETS = {HOURLY_ACTUAL_LOAD_TARGET: HOURLY_ACTUAL_LOAD_ASSET}
# MLflow 不可用時訓練仍保存模型，run 以此標示未被追蹤。
UNTRACKED_RUN_ID = "local_run"
# `{task}__model` materialization metadata：模型版本識別與 MLflow 版本附註（後者可為空）。
MODEL_SHA256_METADATA = "model_sha256"
MLFLOW_MODEL_VERSION_METADATA = "mlflow_model_version"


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
    if task.training is None:
        return TaskPipeline(names=names, assets=(), jobs=(), schedules=())

    # downstream() 讓只掛在特定任務的資產（如 Feast 匯出）隨該任務訓練，不需另列。
    training_job = define_asset_job(
        name=names.training_job,
        selection=AssetSelection.assets(names.features).downstream(),
        description=f"Read {task_id} training data, train, and report its health",
    )
    monitoring_job = define_asset_job(
        name=names.monitoring_job,
        selection=AssetSelection.assets(names.monitoring),
        description=f"Judge the latest {task_id} model against the newest persisted target",
    )
    return TaskPipeline(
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
        try:
            data = load_training_data(
                task,
                _runtime(context),
                as_of=run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW),
            )
        except TaskNotReady as error:
            raise _not_ready_failure(error.readiness) from error
        table = training_table(data)
        return Output(
            table,
            metadata={
                "rows": MetadataValue.int(len(table)),
                "validation_start": MetadataValue.text(data.validation_start.isoformat()),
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
    model_path: str
    training_rows: int


def _model_asset(names: TaskPipelineNames, task: TaskDefinition) -> AssetsDefinition:
    @asset(
        name=names.model,
        group_name=names.task_id,
        description="Train through the runner, save the native model, and track it in MLflow",
        ins={"features": AssetIn(key=AssetKey(names.features))},
    )
    def model(context: AssetExecutionContext, features: pd.DataFrame) -> Output[dict[str, Any]]:
        data = training_data_from_table(task, features)
        trained = fit_task(task, data)
        metrics = {name: float(value) for name, value in trained.metrics.items()}
        as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
        saved = save_model(
            settings.models_dir, task.task_id, _installable(task, trained.model, data, as_of)
        )
        run_id, model_version = _track(context, task, metrics, saved.directory)
        return Output(
            value=dict(
                TrainedModelRecord(
                    task_id=task.task_id,
                    metrics=metrics,
                    run_id=run_id,
                    model_version=model_version,
                    model_path=str(saved.directory),
                    training_rows=len(features),
                )
            ),
            metadata={
                **{name: MetadataValue.float(value) for name, value in metrics.items()},
                MODEL_SHA256_METADATA: MetadataValue.text(saved.sha256),
                MLFLOW_MODEL_VERSION_METADATA: (
                    MetadataValue.null()
                    if model_version is None
                    else MetadataValue.text(model_version)
                ),
            },
        )

    return model


def _installable(
    task: TaskDefinition, model: TaskModel, data: TrainingData, as_of: datetime
) -> TaskModel:
    """A platform-provenance artifact (ADR-0019 §2.1).

    TODO(#476): task types that do not write the artifact format yet save their model alone.
    """
    if require_training(task).task_type in DECLARED_TASK_TYPES:
        return platform_artifact(task, model, data, as_of=as_of)
    return model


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
    @asset(
        name=names.monitoring,
        group_name=names.task_id,
        description="Judge the latest model's metrics with the output contract's health rule",
        required_resource_keys={TIME_SERIES_REPO},
        ins={"model": AssetIn(key=AssetKey(names.model))},
        deps=[AssetKey(TARGET_SOURCE_ASSETS[task.target])],
    )
    def monitoring(context: AssetExecutionContext, model: dict[str, Any]) -> dict[str, Any]:
        """Hourly report: bounded reads only, so the full history is never re-read."""
        try:
            report = monitor_task(
                task,
                _runtime(context),
                model["metrics"],
                as_of=run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW),
            )
        except TaskNotReady as error:
            raise _not_ready_failure(error.readiness) from error
        context.log.info(
            "%s health: %s (%s)", names.task_id, report.health.status, report.health.reason
        )
        return _report_payload(report, training_rows=model["training_rows"])

    return monitoring


def _report_payload(report: MonitoringReport, *, training_rows: int) -> dict[str, Any]:
    return {
        "task_id": report.task_id,
        "status": report.health.status.value,
        "health_reason": report.health.reason,
        "metrics": dict(report.metrics),
        "training_rows": training_rows,
        "target_hours": report.target_hours,
        "latest_target_time": report.latest_target_time.isoformat(),
        "latest_target_value": report.latest_target_value,
    }


def _track(
    context: AssetExecutionContext,
    task: TaskDefinition,
    metrics: dict[str, float],
    model_dir: Path,
) -> tuple[str, str | None]:
    """MLflow outages must not discard a trained model; the gap is logged and marked."""
    try:
        tracked = log_training_run(task, metrics, model_dir)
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
        description=f"Retrain {names.task_id} once its minimum accumulation is met",
        required_resource_keys={TIME_SERIES_REPO},
    )
    def training_schedule(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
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
        description=f"Report {names.task_id} health once a trained model exists",
        required_resource_keys={TIME_SERIES_REPO},
    )
    def monitoring_schedule(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
        cold_start = read_cold_start(
            task,
            runtime=_runtime(context),
            instance=context.instance,
            models_root=settings.models_dir,
        )
        return cold_start.monitoring.run_or_skip(tick_run_request(context))

    return monitoring_schedule


# --- Shared helpers ------------------------------------------------------------------------


def _runtime(context: AssetExecutionContext | ScheduleEvaluationContext) -> TaskRuntime:
    return TaskRuntime.from_composition_root(getattr(context.resources, TIME_SERIES_REPO))


def _not_ready_failure(readiness: TrainingLoadReadiness) -> Failure:
    """Translate the runner's domain error into a Dagster Failure carrying the gap."""
    return Failure(
        description=readiness.reason,
        metadata={
            "valid_hours": MetadataValue.int(readiness.valid_hours),
            "required_hours": MetadataValue.int(readiness.required_hours),
            "legacy_rows": MetadataValue.int(readiness.legacy_rows),
        },
    )
