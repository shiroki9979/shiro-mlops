"""The API process's deployed tasks: model state, readiness and prediction through one module."""

from dataclasses import replace
from datetime import datetime
from unittest.mock import MagicMock

import pandas as pd
import pytest
from sqlalchemy.exc import OperationalError

from shiro_mlops.core.constants import MAX_HORIZON_HOURS
from shiro_mlops.data.cwa_client import CWAForecastRelease, CWATownshipForecast
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.service.served_tasks import (
    Failed,
    Loaded,
    LoadFailed,
    ServedModel,
    ServedTasks,
    ServingFailedError,
    ServingUnavailableError,
    Untrained,
)
from shiro_mlops.tasks.definition import replace_training, require_training
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, UnknownTaskError, deployed_task
from shiro_mlops.tasks.model_store import ModelStore
from shiro_mlops.tasks.runner import InputsUnavailable, Ready, TaskRuntime
from shiro_mlops.tasks.types.base import TaskModel
from tests.helpers import (
    activate,
    canonical_observation_batch,
    declared_for,
    hourly_load_with_weather,
    install_model_double,
    task_runtime,
    unactivated_model_double,
    write_derived_load,
)

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
FRESH_AS_OF = pd.Timestamp(LAST_HOUR) + pd.Timedelta(minutes=30)
UNTRAINED_REASON = "Model is not loaded or trained yet."


@pytest.fixture
def serving_repo(test_repo: TimeSeriesRepository) -> TimeSeriesRepository:
    """Three weeks of fresh nationwide load and Taipei observations, without forecasts."""
    load, weather = hourly_load_with_weather(24 * 21, LAST_HOUR)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return test_repo


def _load(models: ModelStore, repository: TimeSeriesRepository) -> ServedTasks:
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    return ServedTasks.load(
        {task.task_id: task}, models, runtime=task_runtime(repository), clock=lambda: FRESH_AS_OF
    )


def _serving(
    model: TaskModel, runtime: TaskRuntime, as_of: pd.Timestamp = FRESH_AS_OF
) -> ServedTasks:
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    return ServedTasks(
        {task.task_id: task},
        {task.task_id: Loaded(model, "a" * 64)},
        runtime=runtime,
        clock=lambda: as_of,
    )


def test_a_loaded_model_is_ready_and_predicts_the_requested_horizon(
    serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Without forecasts, previous-day observations keep the task serving in degraded mode."""
    served = _serving(fitted_task_model, task_runtime(serving_repo))

    readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
    outcome = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == Ready(ForecastMode.DEGRADED)
    assert outcome.mode == "degraded"
    assert outcome.predictions["datetime"].tolist() == list(
        pd.date_range(LAST_HOUR + pd.Timedelta(hours=1), periods=3, freq="h")
    )


def test_startup_loads_the_model_the_newest_activation_names(
    model_store: ModelStore, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Another stored model, even one saved later, does not serve without an activation (#478)."""
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    active = model_store.save(task.task_id, fitted_task_model)
    activate(model_store, task.task_id, active.sha256)
    unactivated_model_double(model_store, task.task_id)

    state = _load(model_store, serving_repo).served_models()[task.task_id].state

    assert isinstance(state, Loaded)
    assert state.sha256 == active.sha256 == model_store.active_sha256(task.task_id)


def test_an_untrained_task_is_not_ready_and_refuses_to_predict(
    model_store: ModelStore, serving_repo: TimeSeriesRepository
) -> None:
    served = _load(model_store, serving_repo)

    readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
    with pytest.raises(ServingUnavailableError, match=UNTRAINED_REASON):
        served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == Untrained()
    model = served.served_models()[DYNAMIC_HORIZON_FORECAST]
    assert model == ServedModel(
        require_training(deployed_task(DYNAMIC_HORIZON_FORECAST)).task_type, Untrained()
    )
    assert model.state.reason == UNTRAINED_REASON


def test_a_model_that_fails_to_load_leaves_only_its_own_task_unserved(
    model_store: ModelStore, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """A load failure must not pass for "not trained yet" (#204) nor stop other tasks loading."""
    broken = deployed_task(DYNAMIC_HORIZON_FORECAST)
    other = replace(broken, task_id="other_forecast")
    saved = model_store.save(other.task_id, declared_for(fitted_task_model, other.task_id))
    activate(model_store, other.task_id, saved.sha256)
    install_model_double(model_store, broken.task_id)

    served = ServedTasks.load(
        {broken.task_id: broken, other.task_id: other},
        model_store,
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    failed = "Model failed to load: UndeclaredModelError: "
    models = served.served_models()
    load_failure = models[broken.task_id].state
    assert isinstance(load_failure, LoadFailed)
    assert load_failure.reason.startswith(failed)
    assert served.readiness(broken.task_id) == load_failure
    with pytest.raises(ServingUnavailableError, match=f"^{failed}"):
        served.predict(broken.task_id, horizon_hours=3)
    loaded = models[other.task_id].state
    assert isinstance(loaded, Loaded)
    assert loaded.sha256 == saved.sha256


def test_a_model_is_served_by_its_declaration_when_training_params_changed(
    model_store: ModelStore, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Editing the lags in ``[training.params]`` no longer refuses the model (ADR-0019 §2.5)."""
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    saved = model_store.save(shipped.task_id, fitted_task_model)
    activate(model_store, shipped.task_id, saved.sha256)
    edited = replace_training(
        shipped, params=require_training(shipped).params.model_copy(update={"lags": [1]})
    )

    served = ServedTasks.load(
        {edited.task_id: edited},
        model_store,
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    state = served.served_models()[edited.task_id].state
    assert isinstance(state, Loaded)
    assert state.sha256 == saved.sha256
    assert served.readiness(edited.task_id) == Ready(ForecastMode.DEGRADED)
    assert len(served.predict(edited.task_id, horizon_hours=3).predictions) == 3


def _fresh_forecast_release() -> CWAForecastRelease:
    """A Taipei release issued an hour before the anchor, covering the whole horizon."""
    anchor = pd.Timestamp(LAST_HOUR)
    issued_at = anchor - pd.Timedelta(hours=1)
    return CWAForecastRelease(
        dataset_id="F-D0047-089",
        issued_at=issued_at,
        source_updated_at=issued_at,
        fetched_at=issued_at.to_pydatetime(),
        missing_geocodes=(),
        raw_payload={"fixture": "served_tasks"},
        forecasts=tuple(
            CWATownshipForecast(
                valid_from=anchor + pd.Timedelta(hours=hour),
                valid_to=anchor + pd.Timedelta(hours=hour),
                geocode="63000000",
                location_name="臺北市",
                temperature_c=30.0,
                dew_point_c=None,
                apparent_temperature_c=None,
                relative_humidity_pct=70.0,
                probability_of_precipitation_pct=None,
                wind_speed_m_s=None,
                wind_direction=None,
            )
            for hour in range(1, MAX_HORIZON_HOURS + 1)
        ),
    )


def test_a_fresh_forecast_keeps_the_task_ready_and_predicting_in_normal_mode(
    serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    serving_repo.cwa_weather_store.upsert_cwa_forecast_releases([_fresh_forecast_release()])
    served = _serving(fitted_task_model, task_runtime(serving_repo))

    readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
    outcome = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == Ready(ForecastMode.NORMAL)
    assert outcome.mode == "normal"
    assert outcome.weather["temperature"].tolist() == [30.0] * 3


def test_a_stale_load_anchor_makes_the_task_unavailable(
    serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    served = _serving(
        fitted_task_model,
        task_runtime(serving_repo),
        as_of=pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=4),
    )

    readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
    with pytest.raises(ServingUnavailableError, match="^Stale load anchor"):
        served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert isinstance(readiness, InputsUnavailable)
    assert readiness.reason.startswith("Stale load anchor")


def _broken_runtime(error: Exception) -> TaskRuntime:
    """Every hourly actual load read raises ``error``; weather is never reached."""
    hourly_actual_load = MagicMock(spec=HourlyActualLoadStore)
    hourly_actual_load.latest_observation.side_effect = error
    return TaskRuntime(
        hourly_actual_load=hourly_actual_load, cwa_weather=MagicMock(spec=CWAWeatherStore)
    )


def test_unreachable_persistence_makes_the_task_unavailable_and_logs_the_cause(
    fitted_task_model: TaskModel, caplog: pytest.LogCaptureFixture
) -> None:
    """The fixed reason keeps database hosts and SQL out of responses; only the log names them."""
    error = OperationalError("SELECT 1", {}, Exception("connection refused"))
    served = _serving(fitted_task_model, _broken_runtime(error))

    with caplog.at_level("DEBUG", logger="shiro_mlops.service.served_tasks"):
        readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
        with pytest.raises(ServingUnavailableError) as refused:
            served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == InputsUnavailable("Persistence unavailable")
    assert str(refused.value) == "Persistence unavailable"
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert [record.getMessage() for record in warnings] == [
        f"{activity} for task {DYNAMIC_HORIZON_FORECAST}: persistence unavailable: "
        f"OperationalError: {' '.join(str(error).split())}"
        for activity in ("Readiness check", "Prediction")
    ]
    assert all("connection refused" in record.getMessage() for record in warnings)
    assert all("\n" not in record.getMessage() for record in warnings)
    assert not [record for record in caplog.records if record.exc_info]


def test_unexpected_errors_fail_with_their_traceback_logged(
    fitted_task_model: TaskModel, caplog: pytest.LogCaptureFixture
) -> None:
    """Readiness reports an unexpected error as a failed check; prediction fails with it."""
    served = _serving(fitted_task_model, _broken_runtime(RuntimeError("feature column mismatch")))

    with caplog.at_level("ERROR"):
        readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
        with pytest.raises(ServingFailedError, match="^Prediction error: feature column mismatch$"):
            served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == Failed("feature column mismatch")
    logged = [record for record in caplog.records if record.exc_info]
    assert len(logged) == 2
    assert all(DYNAMIC_HORIZON_FORECAST in record.getMessage() for record in logged)


def test_an_unknown_task_is_not_mistaken_for_an_untrained_one(
    model_store: ModelStore, test_repo: TimeSeriesRepository
) -> None:
    served = _load(model_store, test_repo)

    assert served.task(DYNAMIC_HORIZON_FORECAST).task_id == DYNAMIC_HORIZON_FORECAST
    for call in (
        lambda: served.task("no_such_task"),
        lambda: served.readiness("no_such_task"),
        lambda: served.predict("no_such_task", horizon_hours=1),
    ):
        with pytest.raises(UnknownTaskError, match="no_such_task"):
            call()


def test_a_task_without_training_serves_its_activated_model_under_the_declared_task_type(
    model_store: ModelStore, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Only a pin serves such a task (ADR-0020 §2.5), so its model's declaration names the type."""
    task = replace(deployed_task(DYNAMIC_HORIZON_FORECAST), training=None)
    saved = model_store.save(task.task_id, fitted_task_model)
    activate(model_store, task.task_id, saved.sha256)
    unserved = replace(task, task_id="unserved_forecast")

    served = ServedTasks.load(
        {task.task_id: task, unserved.task_id: unserved},
        model_store,
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    models = served.served_models()
    assert models[task.task_id].task_type == "recursive_regression"
    assert isinstance(models[task.task_id].state, Loaded)
    assert models[unserved.task_id] == ServedModel(None, Untrained())
    assert len(served.predict(task.task_id, horizon_hours=3).predictions) == 3
