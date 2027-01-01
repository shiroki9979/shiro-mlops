"""FastAPI dynamic on-demand load forecasting service."""

import asyncio
import logging
import operator
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from functools import cache, reduce
from typing import Annotated, Any, Literal, assert_never

import pandas as pd
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, create_model
from starlette.responses import JSONResponse

from shiro_mlops import __version__
from shiro_mlops.contracts.output_contracts import get_output_contract
from shiro_mlops.core.config import settings
from shiro_mlops.core.constants import DATETIME_COL, DEFAULT_HORIZON_HOURS, MAX_HORIZON_HOURS
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.image_dependencies import verify_image_dependencies
from shiro_mlops.core.schema_migrations import UnknownSchemaMigrationError
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.weather_resolution import ForecastMode, WeatherSourceKind
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import (
    DYNAMIC_HORIZON_FORECAST,
    UnknownTaskError,
    deployed_task,
    deployed_tasks,
)
from shiro_mlops.ml_tasks.model_versions import open_model_versions
from shiro_mlops.ml_tasks.monitoring import read_published_report
from shiro_mlops.ml_tasks.runner import InputsUnavailable, PredictionOutcome, Ready, TaskRuntime
from shiro_mlops.ml_tasks.weighted_weather import HourInputs, PointInput
from shiro_mlops.raw_import.status import AttemptOutcome, ReportedImportState
from shiro_mlops.service.data_explorer import is_data_explorer_enabled
from shiro_mlops.service.data_explorer.router import router as data_explorer_router
from shiro_mlops.service.served_tasks import (
    Failed,
    Loaded,
    LoadFailed,
    ServedModel,
    ServedPrediction,
    ServedReadiness,
    ServedTasks,
    ServingFailedError,
    ServingUnavailableError,
    Untrained,
)

logger = logging.getLogger(__name__)
INPUTS_FIELD = "inputs"
FORECAST_MODE_DESCRIPTION = (
    "Forecast operating mode: normal, or degraded when any weather value was filled "
    "by an observation substitute"
)
MODEL_SHA256_DESCRIPTION = "sha256 of the model that made this prediction"


def _served_task() -> TaskDefinition:
    """/predict is the alias of the dynamic horizon forecast task (ADR-0009)."""
    return deployed_task(DYNAMIC_HORIZON_FORECAST)


def get_served_tasks(request: Request) -> ServedTasks:
    served: ServedTasks = request.app.state.served_tasks
    return served


Served = Annotated[ServedTasks, Depends(get_served_tasks)]
routes = APIRouter()


class TaskModelHealth(BaseModel):
    task_type: str | None = Field(
        description=(
            "Task type of the loaded model's declaration, else of the task's [training]; "
            "null for a task without [training] while no model is loaded"
        )
    )
    model_loaded: bool
    model_sha256: str | None = Field(
        description="sha256 of the model directory version being served; null without a model"
    )
    reason: str | None = Field(
        description="Why no model serves: untrained or the load failure; null when loaded"
    )


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    environment: str
    model_loaded: bool = Field(
        description="Whether the model of the task served by /predict is loaded"
    )
    tasks: dict[str, TaskModelHealth] = Field(description="Model load state of each task")
    data_explorer_enabled: bool


class ReadyResponse(BaseModel):
    status: str
    mode: ForecastMode | None = Field(
        default=None,
        description=f"{FORECAST_MODE_DESCRIPTION}, of a prediction made now; null when not ready",
    )
    model_loaded: bool
    reason: str | None = None
    desired_sha: str | None = Field(
        default=None,
        description=(
            "sha256 of the model the task's desired state names (serving/<task_id>.toml, "
            "or the platform model when nothing is pinned); null when there is none or it "
            "cannot be read. A desired model that does not serve does not change the status"
        ),
    )
    desired_error: str | None = Field(
        default=None,
        description=(
            "Why desired_sha cannot be read, e.g. an invalid serving/<task_id>.toml or "
            "unreachable persistence; null when it was read. Does not change the status"
        ),
    )
    serving_sha: str | None = Field(
        default=None, description="sha256 of the model this process serves; null without one"
    )


class TaskPredictionRequest(BaseModel):
    horizon_hours: int = Field(
        default=DEFAULT_HORIZON_HOURS,
        ge=1,
        le=MAX_HORIZON_HOURS,
        description=(
            f"Hours to predict (1-{MAX_HORIZON_HOURS}): for forecast-weather tasks, the "
            "forecast horizon after the latest actual load; for observed-weather tasks, "
            "how many of the latest window end hours up to that load to score"
        ),
    )


class PredictionRequest(BaseModel):
    horizon_hours: int = Field(
        default=DEFAULT_HORIZON_HOURS,
        ge=1,
        le=MAX_HORIZON_HOURS,
        description=f"Forecast horizon in hours (1-{MAX_HORIZON_HOURS})",
    )
    location: str | None = Field(
        default=None,
        deprecated=True,
        description=(
            "Deprecated and ignored: the forecast subject is always nationwide, "
            "whatever value is sent."
        ),
    )


class InputValue(BaseModel):
    """One weather reference point's value of one field, and where that value came from.

    Every key is always present. The source kind decides which provenance keys hold
    a value: forecasts (three_day, weekly) carry dataset_id, issued_at and
    source_updated_at; station observations carry observed_at; substitutes
    (previous_day_observation, climatology) carry none. Times are Taiwan local time
    in ISO 8601 without an offset.
    """

    value: float | None = Field(
        description="The reference point's own value of the field; null when it has none"
    )
    source: WeatherSourceKind
    dataset_id: str | None
    issued_at: str | None
    source_updated_at: str | None
    observed_at: str | None


Inputs = dict[str, dict[str, InputValue]]
INPUTS_DESCRIPTION = (
    "Weather behind this prediction: weather field → weather reference point alias → "
    "value and source (ADR-0012). The shape stays the same whatever the inputs are."
)


@cache
def _prediction_item(contract_name: str, name: str) -> type[BaseModel]:
    """The output contract's item plus the fixed-shape ``inputs`` object."""
    item = get_output_contract(contract_name).item
    return create_model(
        name,
        __base__=item,
        __doc__=item.__doc__,
        inputs=(Inputs, Field(description=INPUTS_DESCRIPTION)),
    )


def _pascal(snake: str) -> str:
    return "".join(part.title() for part in snake.split("_"))


# WHY-NOT(PredictionItem): /predict 的 item 與動態視界預報任務輸出契約的 item 同形，但名稱沿用既有
# OpenAPI 契約，不改叫 LoadCurvePredictionItem，以免依 schema 名稱產生的用戶端失效。
PredictionItem = _prediction_item(_served_task().output_contract, "PredictionItem")


class PredictionResponse(BaseModel):
    status: str = "success"
    horizon_hours: int
    subject: str = Field(description="Prediction subject whose load is forecast")
    mode: ForecastMode = Field(description=FORECAST_MODE_DESCRIPTION)
    model_sha256: str = Field(description=MODEL_SHA256_DESCRIPTION)
    predictions: list[PredictionItem]  # type: ignore[valid-type]  # 執行期才由任務設定建出的 model


class TaskPredictionEnvelope(BaseModel):
    """Fields every task prediction shares; ``predictions`` follows the output contract."""

    status: str = "success"
    task_id: str
    subject: str = Field(description="Prediction subject of the task")
    mode: ForecastMode = Field(description=FORECAST_MODE_DESCRIPTION)
    model_sha256: str = Field(description=MODEL_SHA256_DESCRIPTION)


@cache
def _task_prediction_response(
    task_id: str, task_type: str | None, output_contract: str
) -> type[TaskPredictionEnvelope]:
    """Response model of one task, told apart from the others by its ``task_id`` constant."""
    item = _prediction_item(output_contract, f"{_pascal(output_contract)}PredictionItem")
    return create_model(
        f"{_pascal(task_id)}TaskPredictionResponse",
        __base__=TaskPredictionEnvelope,
        __doc__=f"Prediction of task {task_id}; items follow its output contract {output_contract}.",
        task_id=(Literal[task_id], ...),
        # WHY-NOT(Literal): 沒有 [training] 的任務只能靠釘選上線，任務類型由載入的成品宣告決定。
        task_type=(str if task_type is None else Literal[task_type], ...),
        output_contract=(Literal[output_contract], ...),
        predictions=(list[item], ...),  # type: ignore[valid-type]  # 執行期才由輸出契約建出的 model
    )


def _response_model(task: TaskDefinition) -> type[TaskPredictionEnvelope]:
    return _task_prediction_response(
        task.task_id,
        None if task.training is None else task.training.task_type,
        task.output_contract,
    )


class MonitoringWarningBody(BaseModel):
    source: Literal["health", "no_platform_win", "desired_not_in_effect", "not_loaded"] = Field(
        description="Which of the four warning sources fired"
    )
    detail: str


class ServingModelBody(BaseModel):
    sha256: str
    provenance: Literal["platform", "handoff"]
    activation_id: int
    activated_at: str
    training_cutoff: str
    training_cutoff_age_hours: float = Field(
        description="Hours from the serving model's training cutoff to the report's as_of"
    )
    pinned: bool = Field(description="Whether the desired state pins the serving model")
    pinned_platform: bool = Field(description="Whether the pinned model has platform provenance")
    standby_platform_sha256: str | None = Field(
        description="The platform model standing by while a platform model is pinned; else null"
    )
    standby_platform_changed: bool | None = Field(
        description="Whether the standby platform model is no longer the pinned one; null unless pinned_platform"
    )


class ModelEvaluationBody(BaseModel):
    target: Literal["serving", "platform"] = Field(description="Which model this evaluation is of")
    sha256: str
    provenance: Literal["platform", "handoff"]
    training_cutoff: str
    core_metric: str
    core_metric_value: float | None = Field(description="null when the window cannot support it")
    health_status: Literal["HEALTHY", "WARNING"] | None = Field(
        description="The output contract's health rule with the task's [health]; null when inconclusive"
    )
    health_reason: str
    window_start: str | None
    window_end: str | None
    origins: int
    beats_serving: bool | None = Field(
        description=(
            "For the platform model while pinned: whether it would pass the gate against the "
            "serving model by the platform win rule (non-inferior within [gate] tolerance); "
            "null when inconclusive or for the serving model"
        )
    )


class UnevaluatedModelBody(BaseModel):
    target: Literal["serving", "platform"]
    sha256: str
    reason: str = Field(description="Why the model could not be loaded, e.g. it was cleaned up")


class DesiredStateBody(BaseModel):
    pinned_model: str | None
    outcome: str = Field(description="The reconciler's planned outcome")
    desired_sha256: str | None
    rejection: str | None = Field(
        description="The reconciler's rejection code; null unless rejected"
    )
    detail: str


class ApiLoadBody(BaseModel):
    activation_id: int
    loaded: bool = Field(description="Whether the API recorded a successful load of the activation")
    deadline: str = Field(description="When a missing load starts to warn")
    latest_failure: str | None


class TrackRecordBody(BaseModel):
    sha256: str
    core_metric: str
    core_metric_value: float | None
    pairs: int
    window_start: str
    window_end: str


class SourceImportBody(BaseModel):
    source_id: str
    state: ReportedImportState = Field(description="never_imported before any import of it")
    last_verified_at: str | None
    last_error_kind: str | None = Field(
        description="Why it was last not verified; kept after a later import verifies it"
    )
    unparseable_count: int


class MonitoringReportBody(BaseModel):
    task_id: str
    as_of: str
    status: Literal["HEALTHY", "WARNING"]
    warnings: list[MonitoringWarningBody]
    serving: ServingModelBody | None = Field(description="null before the first activation")
    evaluations: list[ModelEvaluationBody]
    unevaluated: list[UnevaluatedModelBody] = Field(
        default_factory=list, description="Models the report could not load and did not evaluate"
    )
    desired: DesiredStateBody
    load: ApiLoadBody | None
    platform_days_without_win: int
    track_record: TrackRecordBody | None = Field(
        description="The serving model's core metric on the forecasts it issued; null for tasks that issue none"
    )
    import_outcome: AttemptOutcome | None = Field(
        default=None,
        description=(
            "How the import the monitoring ran first ended; unless completed, states in "
            "import_status may be what earlier imports left. null when the monitoring ran none: importing is off, or "
            "its training run had imported already"
        ),
    )
    import_status: list[SourceImportBody] | None = Field(
        default=None,
        description=(
            "Each raw-response source's import state when the report was made; it never affects "
            "status. null where importing is off and in reports made before it was recorded"
        ),
    )


class TaskMonitoring(BaseModel):
    task_id: str
    report: MonitoringReportBody | None = Field(
        description="The latest report {task_id}__monitoring published; null before its first run or when unreadable"
    )
    error: str | None = Field(description="Why a published report could not be read; else null")


class MonitoringResponse(BaseModel):
    tasks: list[TaskMonitoring]


# 僅供 OpenAPI 描述；各任務的回應模型建構時即已驗證，端點不再以聯集重驗。
TaskPredictionResponse = reduce(
    operator.or_, (_response_model(task) for _, task in sorted(deployed_tasks().items()))
)


@routes.get("/health", response_model=HealthResponse)
def health_check(served: Served) -> HealthResponse:
    """Check API and per-task model health status."""
    tasks = {task_id: _model_health(model) for task_id, model in served.served_models().items()}
    return HealthResponse(
        status="ok",
        version=__version__,
        environment=settings.ENVIRONMENT,
        model_loaded=tasks[DYNAMIC_HORIZON_FORECAST].model_loaded,
        tasks=tasks,
        data_explorer_enabled=is_data_explorer_enabled(),
    )


@routes.get("/ready", response_model=ReadyResponse)
def readiness_check(served: Served) -> ReadyResponse | JSONResponse:
    """Report whether a model and full normal/degraded weather horizon are available."""
    return _readiness(served, DYNAMIC_HORIZON_FORECAST)


@routes.get("/tasks/{task_id}/ready", response_model=ReadyResponse)
def task_readiness_check(task_id: str, served: Served) -> ReadyResponse | JSONResponse:
    """Report whether one task can serve a full-horizon prediction now."""
    return _readiness(served, _task_or_404(served, task_id).task_id)


@routes.post("/predict", response_model=PredictionResponse)
def predict_dynamic_horizon(request: PredictionRequest, served: Served) -> PredictionResponse:
    """Predict dynamic horizon future power loads from persisted weather and load data."""
    served_prediction = _predict(
        served, DYNAMIC_HORIZON_FORECAST, horizon_hours=request.horizon_hours
    )
    outcome = served_prediction.outcome
    rows = _prediction_rows(outcome)
    return PredictionResponse(
        status="success",
        horizon_hours=len(rows),
        subject=outcome.subject,
        mode=outcome.mode,
        model_sha256=served_prediction.model_sha256,
        predictions=rows,
    )


@routes.post(
    "/tasks/{task_id}/predict",
    response_model=None,
    responses={200: {"model": TaskPredictionResponse}},
)
def predict_for_task(
    task_id: str, request: TaskPredictionRequest, served: Served
) -> TaskPredictionEnvelope:
    """Predict with one task; the prediction item schema follows its output contract."""
    task = _task_or_404(served, task_id)
    served_prediction = _predict(served, task.task_id, horizon_hours=request.horizon_hours)
    outcome = served_prediction.outcome
    return _response_model(task)(
        status="success",
        task_id=task.task_id,
        task_type=served.served_models()[task.task_id].task_type,
        output_contract=task.output_contract,
        subject=outcome.subject,
        mode=outcome.mode,
        model_sha256=served_prediction.model_sha256,
        predictions=_prediction_rows(outcome),
    )


@routes.get("/monitoring", response_model=MonitoringResponse)
def monitoring_reports(served: Served) -> MonitoringResponse:
    """The latest monitoring report of each task, as the Dagster monitoring asset published it."""
    return MonitoringResponse(
        tasks=[_task_monitoring(task_id) for task_id in sorted(served.served_models())]
    )


def _task_monitoring(task_id: str) -> TaskMonitoring:
    try:
        payload = read_published_report(settings.monitoring_dir, task_id)
        report = None if payload is None else MonitoringReportBody.model_validate(payload)
    except (OSError, ValueError) as error:
        return TaskMonitoring(task_id=task_id, report=None, error=str(error))
    return TaskMonitoring(task_id=task_id, report=report, error=None)


def _model_health(model: ServedModel) -> TaskModelHealth:
    match model.state:
        case Loaded(sha256=sha256):
            return TaskModelHealth(
                task_type=model.task_type, model_loaded=True, model_sha256=sha256, reason=None
            )
        case Untrained() | LoadFailed() as missing:
            return TaskModelHealth(
                task_type=model.task_type,
                model_loaded=False,
                model_sha256=None,
                reason=missing.reason,
            )
        case unprojected:
            assert_never(unprojected)


def _task_or_404(served: ServedTasks, task_id: str) -> TaskDefinition:
    try:
        return served.task(task_id)
    except UnknownTaskError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


def _readiness(served: ServedTasks, task_id: str) -> ReadyResponse | JSONResponse:
    """A failed readiness check answers 503 like any other not-ready state, never 500.

    The desired and the serving SHA-256 never change the status: a desired model that
    has not taken effect still answers 200 when the serving one is ready.
    """
    report = served.readiness_report(task_id)
    match report.state:
        case Ready(mode=mode):
            return ReadyResponse(status="ready", mode=mode, model_loaded=True, **_shas(report))
        case Untrained() | LoadFailed() as missing:
            return _not_ready(report, model_loaded=False, reason=missing.reason)
        case InputsUnavailable() | Failed() as unserved:
            return _not_ready(report, model_loaded=True, reason=unserved.reason)
        case unprojected:
            assert_never(unprojected)


def _not_ready(report: ServedReadiness, *, model_loaded: bool, reason: str) -> JSONResponse:
    response = ReadyResponse(
        status="not_ready", model_loaded=model_loaded, reason=reason, **_shas(report)
    )
    return JSONResponse(status_code=503, content=response.model_dump())


def _shas(report: ServedReadiness) -> dict[str, str | None]:
    """The report's desired and serving SHA-256 under their ``ReadyResponse`` field names."""
    return {
        "desired_sha": report.desired_sha256,
        "desired_error": report.desired_error,
        "serving_sha": report.serving_sha256,
    }


def _predict(served: ServedTasks, task_id: str, *, horizon_hours: int) -> ServedPrediction:
    """Map an unavailable task to HTTP 503 and an unexpected failure to HTTP 500."""
    try:
        return served.predict(task_id, horizon_hours=horizon_hours)
    except ServingUnavailableError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ServingFailedError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Rows of a frame whose column labels are field names."""
    return [
        {str(column): value for column, value in row.items()} for row in frame.to_dict("records")
    ]


def _prediction_rows(outcome: PredictionOutcome) -> list[dict[str, object]]:
    """Each prediction row with the inputs at the same position, as the contract's item expects."""
    rows = zip(_records(outcome.predictions), outcome.inputs, strict=True)
    return [
        {
            **prediction,
            DATETIME_COL: str(prediction[DATETIME_COL]),
            INPUTS_FIELD: _inputs(hour),
        }
        for prediction, hour in rows
    ]


def _inputs(hour: HourInputs) -> Inputs:
    return {
        field: {alias: _input_value(point) for alias, point in by_alias.items()}
        for field, by_alias in hour.items()
    }


def _input_value(point: PointInput) -> InputValue:
    provenance: dict[str, Any] = dict.fromkeys(
        ("dataset_id", "issued_at", "source_updated_at", "observed_at")
    )
    return InputValue(value=point.value, **(provenance | point.source.as_dict()))


def create_app(
    *, repository: TimeSeriesRepository | None = None, served_tasks: ServedTasks | None = None
) -> FastAPI:
    """Build the API; whatever is not injected is set up at startup from settings.

    Startup fails when a model the newest activation names is not servable
    (``StartupLoadError``). Afterwards the served tasks are refreshed every
    ``MODEL_POLL_INTERVAL_SECONDS``, so a new activation serves without a restart.

    ``repository`` is the composition root: the Data Explorer reads its engine
    and served tasks built at startup read its two task stores. Inject it
    together with ``served_tasks``: injected alone, ``served_tasks`` reads
    through its own stores while the Data Explorer gets the root startup
    builds. Invalid task definitions fail startup, and so does a worktree whose
    production dependencies differ from the ones the image installed.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        verify_image_dependencies(settings.REPO_ROOT, settings.IMAGE_DEPENDENCIES_SHA256_FILE)
        root = repository or _startup_repository()
        app.state.repository = root
        served = served_tasks or _load_served_tasks(root)
        app.state.served_tasks = served
        poller = asyncio.create_task(_poll_activations(served))
        try:
            yield
        finally:
            poller.cancel()
            with suppress(asyncio.CancelledError):
                await poller

    app = FastAPI(
        title="shiro-mlops Dynamic Horizon Load Forecasting API",
        version=__version__,
        lifespan=lifespan,
    )
    # WHY-NOT(repository): 注入的 repository 與 served_tasks 都在建構時放入 app.state，不等 lifespan。
    # 未進入 lifespan 的 TestClient 也會呼叫端點；改等 lifespan 時，get_served_tasks
    # 與營運資料檢視器的 _engine 讀 app.state 會拋 AttributeError。
    if repository is not None:
        app.state.repository = repository
    if served_tasks is not None:
        app.state.served_tasks = served_tasks
    app.include_router(routes)
    app.include_router(data_explorer_router)
    return app


def _load_served_tasks(root: TimeSeriesRepository) -> ServedTasks:
    """Load every task's activated model; a model that is not servable stops startup."""
    models = open_model_versions(
        root.engine,
        models_root=settings.models_dir,
        handoffs_root=settings.handoffs_dir,
        serving_dir=settings.serving_dir,
    )
    return ServedTasks.load(
        deployed_tasks(),
        models,
        loads=ModelLoadStore(root.engine),
        runtime=TaskRuntime.from_composition_root(root),
        clock=taiwan_now,
        desired=lambda task: models.plan(task).desired_sha256,
    )


async def _poll_activations(served: ServedTasks) -> None:
    """Every ``MODEL_POLL_INTERVAL_SECONDS``, swap in the models newer activations name."""
    while True:
        await asyncio.sleep(settings.MODEL_POLL_INTERVAL_SECONDS)
        await asyncio.to_thread(served.refresh)


def _startup_repository() -> TimeSeriesRepository:
    """The schema is ensured once here, so requests do not rerun its DDL.

    An unreachable database only logs: readiness then fails on its own until the
    database is back. A database migrated by a newer program version stops startup
    instead (ADR-0017), because that database is reachable and readiness would pass.
    """
    if settings.ENVIRONMENT != "test":
        try:
            from shiro_mlops.core.database import init_db

            init_db()
        except UnknownSchemaMigrationError:
            raise
        except Exception:
            logger.exception("Database initialization failed; readiness will remain unavailable.")
    return TimeSeriesRepository(auto_init=False)


app = create_app()
