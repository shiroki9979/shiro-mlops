"""Asset factory: Dagster assets, jobs, and schedules generated per ML task (ADR-0009).

Each task definition with a ``[training]`` table yields ``{task_id}__features`` ->
``{task_id}__model`` -> ``{task_id}__monitoring``, a training job and a monitoring
job, and their schedules in Asia/Taipei time. A task without ``[training]`` serves
only pinned models and yields the monitoring asset, job and schedule alone: monitoring
replays the serving model and reads the platform records, never the training result.
Ingestion assets stay source-centric and shared,
so no task ever triggers an external API or reads snapshot tables. Assets only
talk to the runner; task types never see Dagster
(tests/unit/test_task_type_import_boundary.py).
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
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.forecast_track_record import ForecastTrackRecordStore
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
    Verdict,
)
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.pipelines.cold_start import read_training_decision
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of, tick_run_request
from shiro_mlops.pipelines.schedules import CWA_OBSERVATION_ASSET, HOURLY_ACTUAL_LOAD_ASSET
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.tracking import log_training_run
from shiro_mlops.tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.tasks.artifact import platform_artifact
from shiro_mlops.tasks.definition import HOURLY_ACTUAL_LOAD_TARGET, TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.tasks.gate import Contender, GateMatch, gate_candidate
from shiro_mlops.tasks.model_store import load_model_with_sha256, model_directory_sha256
from shiro_mlops.tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.tasks.monitoring import PlatformRecords, monitor_serving, publish_report
from shiro_mlops.tasks.platform_model import platform_model_sha256
from shiro_mlops.tasks.retention import TaskRetention, remove_replaced_platform_model
from shiro_mlops.tasks.runner import (
    TaskNotReady,
    TaskRuntime,
    fit_task,
    load_training_data,
    training_data_from_table,
    training_table,
)
from shiro_mlops.tasks.servability import check_servability
from shiro_mlops.tasks.serving_state import ServingStateError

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
        return TaskPipeline(
            names=names,
            assets=(_monitoring_asset(names, task),),
            jobs=(monitoring_job,),
            schedules=(_monitoring_schedule(names, monitoring_job, task),),
        )

    # downstream() 讓只掛在特定任務的資產（如 Feast 匯出）隨該任務訓練，不需另列。
    training_job = define_asset_job(
        name=names.training_job,
        selection=AssetSelection.assets(names.features).downstream(),
        description=f"Read {task_id} training data, train, and report on the serving model",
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
        data = training_data_from_table(task, features)
        trained = fit_task(task, data)
        metrics = {name: float(value) for name, value in trained.metrics.items()}
        as_of = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
        engine = getattr(context.resources, TIME_SERIES_REPO).engine
        candidate = platform_artifact(
            task,
            trained.model,
            data,
            as_of=as_of,
            commit=WorktreeUpdateStore(engine).latest_commit(),
        )
        with TemporaryDirectory(prefix=f"{task.task_id}-candidate-") as staging:
            directory = Path(staging) / "artifact"
            candidate.save(directory)
            sha256 = model_directory_sha256(directory)
            _require_servable(engine, task, directory, sha256)
            gated = gate_platform_result(
                engine, task, Contender(sha256, candidate), _runtime(context), as_of=as_of
            )
            _log_replaced(context, task.task_id, gated.replaced)
            run_id, model_version = _track(context, task, metrics, gated, directory)
        return Output(
            value=dict(
                TrainedModelRecord(
                    task_id=task.task_id,
                    metrics=metrics,
                    run_id=run_id,
                    model_version=model_version,
                    model_path=None if gated.installed is None else str(gated.installed),
                    training_rows=len(features),
                    gate_verdict=gated.verdict.verdict.value,
                )
            ),
            metadata={
                **{name: MetadataValue.float(value) for name, value in metrics.items()},
                MODEL_SHA256_METADATA: MetadataValue.text(sha256),
                MLFLOW_MODEL_VERSION_METADATA: (
                    MetadataValue.null()
                    if model_version is None
                    else MetadataValue.text(model_version)
                ),
                **_gate_metadata(gated.recorded),
            },
        )

    return model


def platform_model_versions(engine: Engine) -> ModelVersions:
    """The model versions on ``DATA_DIR/models`` and ``DATA_DIR/handoffs``, after adopting models of the earlier layout.

    Every Dagster reader and writer of models opens them here, so the first one
    after the upgrade adopts each deployed task's model (``ModelStore.adopt_existing``);
    later calls find nothing to adopt. The API mounts the models read-only and never
    adopts.
    """
    models = _open_without_adopting(engine)
    for task_id in sorted(deployed_tasks()):
        models.store.adopt_existing(task_id)
    return models


def _open_without_adopting(engine: Engine) -> ModelVersions:
    """The same model versions for a caller that asks only for a desired state; touches no database."""
    return open_model_versions(
        engine,
        models_root=settings.models_dir,
        handoffs_root=settings.handoffs_dir,
        serving_dir=settings.serving_dir,
    )


def _require_servable(engine: Engine, task: TaskDefinition, directory: Path, sha256: str) -> None:
    """Record the servability check of the platform's result; one that is not servable fails the run."""
    report = check_servability(directory, task, expected_sha256=sha256)
    ServabilityReportStore(engine).record(
        task.task_id,
        sha256,
        provenance=Provenance.PLATFORM,
        stage=report.stage.value,
        violations=tuple(
            {"rule": v.rule.value, "path": v.path, "message": v.message} for v in report.violations
        ),
        platform_commit=WorktreeUpdateStore(engine).latest_commit(),
    )
    if not report.servable:
        raise Failure(
            description=f"{task.task_id} training result is not servable:\n{report.to_text()}",
            metadata={
                MODEL_SHA256_METADATA: MetadataValue.text(sha256),
                "servability_rules": MetadataValue.text(
                    ", ".join(rule.value for rule in report.rules)
                ),
            },
        )


@dataclass(frozen=True)
class ReplacedModel:
    """The platform model a winner replaced, and whether it was removed at once."""

    sha256: str
    removed: bool
    kept_because: str | None = None
    """Why removal was left to the daily cleanup without checking: the desired state is unreadable."""


@dataclass(frozen=True)
class GatedResult:
    """The gate verdict on a platform training result, and where it was installed if it won."""

    recorded: RecordedGateVerdict
    installed: Path | None
    replaced: ReplacedModel | None = None
    """The platform model the winner replaced; ``None`` when it lost or replaced none."""

    @property
    def verdict(self) -> GateVerdict:
        return self.recorded.verdict


def gate_platform_result(
    engine: Engine,
    task: TaskDefinition,
    candidate: Contender,
    runtime: TaskRuntime,
    *,
    as_of: datetime,
) -> GatedResult:
    """Gate the result against the platform model (the naive baseline before one exists).

    Only a ``passed`` result is stored, and its verdict makes it the platform model;
    ``failed`` and ``inconclusive`` leave the platform model as it was. The platform
    model a winner replaces is removed at once if it never served (``_remove_replaced``).
    No activation is written here: the reconciler (``serving_reconciler``) makes the
    platform model serve when nothing is pinned, and leaves it standing by while
    something is.
    """
    models = platform_model_versions(engine)
    verdicts = GateVerdictStore(engine)
    opponent_sha256 = platform_model_sha256(
        task.task_id, activations=models.store.activations, verdicts=verdicts
    )
    opponent = (
        None
        if opponent_sha256 is None
        else Contender(
            opponent_sha256, load_model_with_sha256(models.store.root, task, opponent_sha256).model
        )
    )
    outcome = gate_candidate(
        GateMatch(task, candidate, opponent, Provenance.PLATFORM, as_of=as_of), runtime, verdicts
    )
    if outcome.recorded.verdict.verdict is not Verdict.PASSED:
        return GatedResult(outcome.recorded, installed=None)
    saved = models.store.save(task.task_id, candidate.model)
    if saved.sha256 != candidate.sha256:
        raise RuntimeError(
            f"{task.task_id} result stored as {saved.sha256}, not the {candidate.sha256} the gate judged"
        )
    if opponent_sha256 is None:
        return GatedResult(outcome.recorded, installed=saved.directory)
    replaced = _remove_replaced(task.task_id, opponent_sha256, models)
    return GatedResult(outcome.recorded, installed=saved.directory, replaced=replaced)


def _remove_replaced(task_id: str, replaced_sha256: str, models: ModelVersions) -> ReplacedModel:
    """Remove the replaced platform model if it never served and is not pinned.

    The winner is already stored, so an unreadable ``serving/<task_id>.toml`` does not
    fail the run: the replaced model stays for ``platform_model_cleanup_job``, which
    fails on the same file until it is fixed.
    """
    try:
        desired = models.desired_state(task_id)
    except ServingStateError as error:
        return ReplacedModel(replaced_sha256, removed=False, kept_because=str(error))
    removed = remove_replaced_platform_model(
        TaskRetention(task_id, models, desired), replaced_sha256
    )
    return ReplacedModel(replaced_sha256, removed=removed)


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
        records = _platform_records(engine, task)
        report = monitor_serving(
            task,
            _runtime(context),
            records.models.desired_state(task.task_id),
            records,
            as_of=run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW),
        )
        for warning in report.warnings:
            context.log.warning("%s %s: %s", names.task_id, warning.source, warning.detail)
        payload = report.to_payload()
        publish_report(settings.monitoring_dir, payload)
        return payload

    return monitoring


def _platform_records(engine: Engine, task: TaskDefinition) -> PlatformRecords:
    # SYNC(src/shiro_mlops/pipelines/issuing.py): ISSUED_FORECAST_TASK is the only task that
    # issues forecasts; issuing imports this module, so its constant cannot be imported here.
    issues_forecasts = task.task_id == DYNAMIC_HORIZON_FORECAST
    return PlatformRecords(
        models=platform_model_versions(engine),
        verdicts=GateVerdictStore(engine),
        loads=ModelLoadStore(engine),
        servability=ServabilityReportStore(engine),
        track_record=ForecastTrackRecordStore(engine) if issues_forecasts else None,
    )


def _track(
    context: AssetExecutionContext,
    task: TaskDefinition,
    metrics: dict[str, float],
    gated: GatedResult,
    model_dir: Path,
) -> tuple[str, str | None]:
    """MLflow outages must not discard a trained model; the gap is logged and marked."""
    verdict = gated.verdict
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
        "gate_verdict_id": str(gated.recorded.id),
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
