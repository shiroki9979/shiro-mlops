"""Issue one forecast at a resolved issue time and name how the issue ended (ADR-0013).

The issue time arrives already resolved: which runs carry one, and whether a run
started soon enough after its tick to use it, is decided in
src/shiro_mlops/pipelines/execution_origin.py before anything here runs. From
that issue time an issue ends in exactly one ``IssuingOutcome``. An issue time
already on record is never forecast again or overwritten, whether the record is
found before forecasting or only when writing.

The schedule and the issue read the same decision on whether a model can issue
(``issuing_decision``), which comes from the task's cold-start stage: the platform records
and the model store count, never the minimum accumulation, the load store or Dagster's
event log. Where this stack imports raw responses, the issue imports before it forecasts and
keeps how that import ended and how far each source had come; whatever it comes to, the issue
forecasts on what is committed by then (ADR-0021 §2.5). The issue loads the serving model
through ``ModelVersions``, which refuses one the platform cannot serve, and records its
SHA-256. The Dagster instance is read only for the MLflow version note.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from dagster import DagsterInstance

from shiro_mlops.contracts.output_contracts import PREDICTION_COL
from shiro_mlops.core.constants import DATETIME_COL, MAX_HORIZON_HOURS
from shiro_mlops.data.issued_forecast import (
    ImportAtIssue,
    IssuedForecast,
    IssuedForecastStep,
    SourceAtIssue,
)
from shiro_mlops.data.issued_forecast_repository import IssuedForecastRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.model_store import LoadedModel
from shiro_mlops.ml_tasks.model_versions import ModelLoadError, ModelNotStoredError, ModelVersions
from shiro_mlops.ml_tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.ml_tasks.runner import (
    PredictionOutcome,
    TaskRuntime,
    predict_task,
)
from shiro_mlops.pipelines.cold_start import ScheduleDecision, read_issuing_decision
from shiro_mlops.pipelines.task_pipelines import latest_recorded_model
from shiro_mlops.raw_import.run_start import RunStartImport

# SYNC(src/shiro_mlops/pipelines/smoke_check.py, docs/reference/dagster-schedules.md): 排程名稱由
# smoke_check.ISSUED_FORECAST_SCHEDULES 重述為部署契約（文件第 6 項）
ISSUED_FORECAST_SCHEDULE = "issued_forecast_schedule"
ISSUED_FORECAST_TASK = DYNAMIC_HORIZON_FORECAST


@dataclass(frozen=True)
class Issued:
    """The forecast was written as the record of its issue time."""

    forecast: IssuedForecast
    imported: RunStartImport | None = None


@dataclass(frozen=True)
class AlreadyIssued:
    """The issue time already had a record; nothing was written.

    ``imported`` is set only when the record appeared while this issue was forecasting.
    """

    imported: RunStartImport | None = None


@dataclass(frozen=True)
class ModelUnavailable:
    """No model can issue: none serves or the serving one is not stored (``reason`` is the
    schedule's skip reason), or it does not hash to its name or is not servable (``reason``
    says why)."""

    reason: str
    imported: RunStartImport | None = None


@dataclass(frozen=True)
class ForecastUnavailable:
    """The runner could not produce a forecast; the issue time stays unissued and is not backfilled."""

    reason: str
    imported: RunStartImport | None = None


IssuingOutcome = Issued | AlreadyIssued | ModelUnavailable | ForecastUnavailable
"""How an issue ended; ``imported`` is what its import came to, ``None`` when it ran none."""


def issue_forecast(
    issued_at: datetime,
    *,
    store: IssuedForecastRepository,
    runtime: TaskRuntime,
    instance: DagsterInstance,
    models: ModelVersions,
    import_first: Callable[[], RunStartImport | None] = lambda: None,
) -> IssuingOutcome:
    """Forecast as of ``issued_at`` and keep it, unless that issue time is already on record.

    ``import_first`` runs once, before anything ingested is read, and not at all for an issue
    time on record.
    """
    if store.exists(issued_at):
        return AlreadyIssued()
    imported = import_first()
    outcome = _forecast_and_keep(
        issued_at,
        store=store,
        runtime=runtime,
        instance=instance,
        models=models,
        import_state=None if imported is None else _import_state(imported),
    )
    return replace(outcome, imported=imported)


def _import_state(imported: RunStartImport) -> ImportAtIssue:
    return ImportAtIssue(
        outcome=imported.outcome.value,
        sources=tuple(
            SourceAtIssue(record.source_id, str(record.state), record.watermark)
            for record in imported.records.values()
        ),
    )


def _forecast_and_keep(
    issued_at: datetime,
    *,
    store: IssuedForecastRepository,
    runtime: TaskRuntime,
    instance: DagsterInstance,
    models: ModelVersions,
    import_state: ImportAtIssue | None,
) -> IssuingOutcome:
    loaded = _load_model(models)
    if isinstance(loaded, ModelUnavailable):
        return loaded
    try:
        prediction = predict_task(
            deployed_task(ISSUED_FORECAST_TASK),
            loaded.model,
            runtime,
            as_of=issued_at,
            horizon_hours=MAX_HORIZON_HOURS,
        )
    except TaskUnavailableError as error:
        return ForecastUnavailable(str(error))
    forecast = _issued_forecast(
        issued_at,
        prediction,
        loaded,
        mlflow_model_version=_mlflow_model_version_note(instance, loaded.sha256),
        import_state=import_state,
    )
    if not store.insert(forecast):
        return AlreadyIssued()
    return Issued(forecast)


def issuing_decision(models: ModelVersions) -> ScheduleDecision:
    """Whether the issued forecast's task has a stored serving model, or why it cannot issue."""
    return read_issuing_decision(ISSUED_FORECAST_TASK, models=models)


def _load_model(models: ModelVersions) -> LoadedModel | ModelUnavailable:
    """Load only when issuing may run; otherwise answer with the issuing schedule's skip reason.

    The decision is read again when loading finds nothing: the directory can vanish
    between the decision and the load, and the second read names what is missing now.
    """
    decision = issuing_decision(models)
    if decision.runs:
        serving = models.serving_activation(ISSUED_FORECAST_TASK)
        if serving is not None:
            try:
                return models.load_serving(deployed_task(ISSUED_FORECAST_TASK), serving)
            except ModelNotStoredError:
                pass
            except ModelLoadError as error:
                return ModelUnavailable(str(error))
        decision = issuing_decision(models)
    return ModelUnavailable(
        decision.skip_reason
        or f"{ISSUED_FORECAST_TASK} model changed while loading; the next tick loads it again."
    )


def _mlflow_model_version_note(instance: DagsterInstance, loaded_sha256: str) -> str | None:
    """The latest model materialization's MLflow version, only if it recorded the loaded model.

    Read from the Dagster instance, never from MLflow. Training may finish between
    loading the model and this read, so a hash mismatch, missing metadata or an
    empty version leaves the note empty rather than naming the wrong model.
    """
    recorded = latest_recorded_model(instance, ISSUED_FORECAST_TASK)
    if recorded is None or recorded.sha256 != loaded_sha256:
        return None
    return recorded.mlflow_model_version


def _issued_forecast(
    issued_at: datetime,
    prediction: PredictionOutcome,
    loaded: LoadedModel,
    *,
    mlflow_model_version: str | None,
    import_state: ImportAtIssue | None,
) -> IssuedForecast:
    """Keep every step the model produced, unfiltered and without weather."""
    return IssuedForecast(
        issued_at=issued_at,
        load_anchor=prediction.load_anchor.to_pydatetime(),
        status=prediction.mode,
        model_sha256=loaded.sha256,
        mlflow_model_version=mlflow_model_version,
        steps=tuple(
            IssuedForecastStep(
                target_hour=target_hour.to_pydatetime(), predicted_load_mw=float(load_mw)
            )
            for target_hour, load_mw in zip(
                prediction.predictions[DATETIME_COL],
                prediction.predictions[PREDICTION_COL],
                strict=True,
            )
        ),
        import_state=import_state,
    )
