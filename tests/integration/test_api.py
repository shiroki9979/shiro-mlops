"""Integration tests for FastAPI endpoints."""

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from shiro_mlops.contracts.task_type import TaskModel, TrainingData
from shiro_mlops.core.config import settings
from shiro_mlops.core.schema_migrations import UnknownSchemaMigrationError
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore, HourlyLoadObservation
from shiro_mlops.data.model_load_store import LoadOutcome, ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.artifact import DeclaredModel, platform_artifact
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.monitoring import publish_report
from shiro_mlops.ml_tasks.runner import (
    MissingLoadHistoryError,
    StaleLoadAnchorError,
    TaskRuntime,
    WeatherUnavailableError,
)
from shiro_mlops.service.api import app, create_app
from shiro_mlops.service.served_tasks import (
    MODEL_NOT_LOADED_REASON,
    Loaded,
    LoadFailed,
    ServedTasks,
    StartupLoadError,
)
from shiro_mlops.task_types import get_task_type
from tests.helpers import (
    ModelHost,
    activate,
    canonical_observation_batch,
    declared_for,
    derived_hourly_load,
    hourly_load_with_weather,
    install_model_double,
    model_host_on,
    override_task_policies,
    rfc3339,
    task_runtime,
    train_declared,
    with_dynamic_horizon_lookback,
    write_derived_load,
)

HIGH_LOAD_ALERT = "high_load_alert"
ANOMALY_TASK = "load_pattern_anomaly"
# _fresh_inputs 的最後一筆實際負載為 2026-08-21 23:00。
FRESH_REQUEST_TIME = pd.Timestamp("2026-08-22 00:00")
SERVED_SHA256 = "0" * 64


def _client(
    models: dict[str, TaskModel],
    runtime: TaskRuntime,
    *,
    as_of: pd.Timestamp = FRESH_REQUEST_TIME,
) -> TestClient:
    """The API serving ``models`` for the deployed tasks through ``runtime`` as of ``as_of``."""
    served = ServedTasks(
        deployed_tasks(),
        {task_id: Loaded(model, SERVED_SHA256) for task_id, model in models.items()},
        runtime=runtime,
        clock=lambda: as_of,
    )
    return TestClient(create_app(served_tasks=served))


def _fake_runtime() -> TaskRuntime:
    """Spec'd fakes of the two task stores; each test configures only the reads it needs."""
    return TaskRuntime(
        hourly_actual_load=MagicMock(spec=HourlyActualLoadStore),
        cwa_weather=MagicMock(spec=CWAWeatherStore),
    )


def test_api_health_endpoint() -> None:
    """Test /health status endpoint."""
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "version" in data
    assert "environment" in data


def test_app_startup_skips_timescale_initialization_in_test_environment(monkeypatch) -> None:
    """測試環境啟動 API 時不得連線預設 TimescaleDB。"""
    initialization_calls: list[None] = []
    monkeypatch.setattr(
        "shiro_mlops.core.database.init_db", lambda: initialization_calls.append(None)
    )

    with TestClient(app):
        pass

    assert initialization_calls == []


def test_app_startup_fails_on_a_database_migrated_by_a_newer_program_version(monkeypatch) -> None:
    """不支援降版（ADR-0017）：資料庫連得上、資料也在，啟動後 /ready 會回報就緒，所以啟動必須失敗。"""

    def refuse_schema_setup() -> None:
        raise UnknownSchemaMigrationError("0099_from_newer")

    monkeypatch.setattr(settings, "ENVIRONMENT", "local")
    monkeypatch.setattr("shiro_mlops.core.database.init_db", refuse_schema_setup)

    with pytest.raises(UnknownSchemaMigrationError, match="0099_from_newer"), TestClient(app):
        pass


def test_api_ready_reports_cold_start_without_constructing_a_cwa_client(
    test_repo: TimeSeriesRepository,
) -> None:
    """An empty database is live but not ready until ingestion and training complete."""
    response = _client({}, task_runtime(test_repo)).get("/ready")

    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"


def test_api_ready_reports_normal_or_degraded_weather_mode(
    fitted_task_model: TaskModel, test_repo: TimeSeriesRepository
) -> None:
    """Readiness exposes a usable full-horizon weather mode from persisted sources."""
    last_hour = datetime(2026, 9, 20, 23, 0)
    load, weather = hourly_load_with_weather(24 * 21, last_hour)
    write_derived_load(test_repo.engine, load)
    # 沒有鄉鎮預報，只能以測站前日觀測補足視界，故為降級。
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    client = _client(
        {DYNAMIC_HORIZON_FORECAST: fitted_task_model},
        task_runtime(test_repo),
        as_of=pd.Timestamp(last_hour) + pd.Timedelta(minutes=30),
    )

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json()["mode"] == "degraded"


def _serve_fitted_forecaster(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> tuple[TestClient, TaskRuntime]:
    """Serve a fitted model from stores holding fresh load and forecast rows."""
    runtime = _fresh_inputs(
        with_dynamic_horizon_lookback(taipower_raw_df), cwa_obs_df, cwa_forecast_df
    )
    return _client({DYNAMIC_HORIZON_FORECAST: fitted_task_model}, runtime), runtime


def _fresh_inputs(
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> TaskRuntime:
    """Stores holding fresh load and forecast rows as of ``FRESH_REQUEST_TIME``."""
    runtime = _fake_runtime()
    anchor = taipower_raw_df.iloc[-1]
    runtime.hourly_actual_load.latest_observation.return_value = HourlyLoadObservation(
        hour=anchor["datetime"].to_pydatetime(), load_mw=float(anchor["load_mw"])
    )
    runtime.hourly_actual_load.series.return_value = taipower_raw_df
    runtime.cwa_weather.fetch_cwa_station_observations.return_value = cwa_obs_df.rename(
        columns={
            "datetime": "observed_at",
            "temperature": "temperature_c",
            "relative_humidity": "relative_humidity_pct",
        }
    )
    runtime.cwa_weather.fetch_cwa_forecast_rows.return_value = cwa_forecast_df.assign(
        dataset_id="F-D0047-089",
        issued_at=pd.Timestamp("2026-08-21 22:00"),
        source_updated_at=pd.Timestamp("2026-08-21 22:10"),
        valid_from=lambda frame: frame["datetime"],
        valid_to=lambda frame: frame["datetime"],
        geocode="63000050",
    ).rename(columns={"temperature": "temperature_c", "relative_humidity": "relative_humidity_pct"})
    return runtime


def test_api_predict_dynamic_horizon(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """Test dynamic horizon prediction endpoint."""
    client, _ = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    response = client.post("/predict", json={"horizon_hours": 12})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert data["horizon_hours"] == 12
    assert len(data["predictions"]) == 12
    assert data["predictions"][0]["predicted_load_mw"] > 0
    assert data["subject"] == "nationwide"
    assert "location" not in data


def test_each_item_echoes_its_inputs_per_field_and_reference_point_with_value_and_source(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """The weather echo is one fixed-shape object: field → point → value and source."""
    client, _ = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    item = client.post("/predict", json={"horizon_hours": 1}).json()["predictions"][0]

    assert set(item) == {"datetime", "predicted_load_mw", "inputs"}
    assert set(item["inputs"]) == {"temperature", "relative_humidity"}
    taipei = item["inputs"]["temperature"]["Taipei"]
    assert set(taipei) == {
        "value",
        "source",
        "dataset_id",
        "issued_at",
        "source_updated_at",
        "observed_at",
    }
    assert isinstance(taipei["value"], float)
    if taipei["source"] in {"three_day", "weekly"}:
        assert taipei["dataset_id"] is not None
    assert taipei["observed_at"] is None


def test_api_predict_ignores_legacy_location_and_reads_nationwide_subject(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """A legacy location request cannot change the nationwide load subject."""
    client, runtime = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    response = client.post("/predict", json={"horizon_hours": 6, "location": "Kaohsiung"})

    assert response.status_code == 200
    assert response.json()["subject"] == "nationwide"
    assert runtime.hourly_actual_load.series.call_args.kwargs["subject"] == "nationwide"


def test_api_predict_reads_weather_from_the_weather_reference_point(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """Weather comes from the catalog's reference point, independently of the prediction subject."""
    client, runtime = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    client.post("/predict", json={"horizon_hours": 1})

    taipei = settings.cwa_locations["Taipei"]
    store = runtime.cwa_weather
    assert store.fetch_cwa_forecast_rows.call_args.kwargs["geocode"] == taipei.geocode
    assert store.fetch_cwa_station_observations.call_args.kwargs["station_id"] == (
        taipei.station_id
    )


def test_api_predict_on_demand_does_not_issue_a_forecast(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """Only scheduled issues count (ADR-0013): an on-demand /predict only reads the stores."""
    client, runtime = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    response = client.post("/predict", json={"horizon_hours": 12})

    assert response.status_code == 200, response.text
    assert {name for name, _args, _kwargs in runtime.hourly_actual_load.method_calls} <= {
        "latest_observation",
        "series",
    }
    assert {name for name, _args, _kwargs in runtime.cwa_weather.method_calls} <= {
        "fetch_cwa_station_observations",
        "fetch_cwa_forecast_rows",
    }


def test_openapi_marks_predict_location_as_optional_and_deprecated() -> None:
    schemas = app.openapi()["components"]["schemas"]
    request_schema = schemas["PredictionRequest"]

    assert "location" not in request_schema.get("required", [])
    assert request_schema["properties"]["location"]["deprecated"] is True
    assert "subject" in schemas["PredictionResponse"]["properties"]
    assert "location" not in schemas["PredictionResponse"]["properties"]


def test_task_predict_matches_the_predict_alias(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """Under ADR-0009, /predict and the dynamic-horizon task endpoint return the same forecast."""
    client, _ = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    alias = client.post("/predict", json={"horizon_hours": 12}).json()
    task = client.post(
        f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 12}
    ).json()

    assert task["status"] == "success"
    assert task["task_id"] == DYNAMIC_HORIZON_FORECAST
    assert task["task_type"] == "recursive_regression"
    assert task["subject"] == alias["subject"] == "nationwide"
    assert task["mode"] == alias["mode"]
    assert len(task["predictions"]) == 12
    assert task["predictions"] == alias["predictions"]
    assert task["model_sha256"] == alias["model_sha256"] == SERVED_SHA256


def test_task_endpoints_answer_404_for_an_unknown_task() -> None:
    client = _client({}, _fake_runtime())

    predict = client.post("/tasks/no_such_task/predict", json={"horizon_hours": 1})
    ready = client.get("/tasks/no_such_task/ready")

    assert predict.status_code == 404
    assert "no_such_task" in predict.json()["detail"]
    assert ready.status_code == 404


def test_task_predict_answers_503_when_the_task_model_is_not_loaded() -> None:
    response = _client({}, _fake_runtime()).post(
        f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 1}
    )

    assert response.status_code == 503
    assert response.json()["detail"] == MODEL_NOT_LOADED_REASON


@pytest.mark.parametrize(
    "error",
    [
        MissingLoadHistoryError("No persisted nationwide load history is available."),
        StaleLoadAnchorError("Stale load anchor: latest actual load lags request time."),
        WeatherUnavailableError("Weather coverage is unavailable."),
    ],
)
def test_task_predict_answers_503_when_serving_inputs_are_unavailable(
    error: Exception, fitted_task_model: TaskModel
) -> None:
    """The task endpoint and alias both return 503 when load history, anchor freshness, or weather is unavailable."""
    runtime = _fake_runtime()
    runtime.hourly_actual_load.latest_observation.side_effect = error
    client = _client({DYNAMIC_HORIZON_FORECAST: fitted_task_model}, runtime)

    task = client.post(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 1})
    alias = client.post("/predict", json={"horizon_hours": 1})

    assert task.status_code == alias.status_code == 503
    assert task.json()["detail"] == alias.json()["detail"] == str(error)


def test_dynamic_horizon_with_a_missing_lookback_hour_answers_503(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    """One missing actual load hour before a fresh anchor makes predict and ready return 503."""
    load = with_dynamic_horizon_lookback(taipower_raw_df)
    missing = load["datetime"].max() - pd.Timedelta(hours=24)
    client = _client(
        {DYNAMIC_HORIZON_FORECAST: fitted_task_model},
        _fresh_inputs(load[load["datetime"] != missing], cwa_obs_df, cwa_forecast_df),
    )

    predicted = client.post(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 6})
    ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")

    assert predicted.status_code == 503
    assert "167 nationwide load hours in the 168-hour window" in predicted.json()["detail"]
    assert ready.status_code == 503
    assert "168-hour window" in ready.json()["reason"]


def test_unexpected_task_errors_answer_not_ready_and_500(fitted_task_model: TaskModel) -> None:
    """Unexpected errors make readiness not_ready and prediction an HTTP 500 with the cause."""
    runtime = _fake_runtime()
    runtime.hourly_actual_load.latest_observation.side_effect = RuntimeError(
        "feature column mismatch"
    )
    client = _client({DYNAMIC_HORIZON_FORECAST: fitted_task_model}, runtime)

    ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")
    predict = client.post(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 1})

    assert ready.status_code == 503
    assert ready.json()["reason"] == "feature column mismatch"
    assert predict.status_code == 500
    assert predict.json()["detail"] == "Prediction error: feature column mismatch"


def test_unreachable_persistence_gives_ready_and_predict_one_fixed_reason_and_no_traceback(
    caplog: pytest.LogCaptureFixture, fitted_task_model: TaskModel
) -> None:
    """An outage is an expected unavailability: both endpoints say the same fixed text, and
    the database error, which names hosts and SQL, reaches only a warning in the log."""
    runtime = _fake_runtime()
    runtime.hourly_actual_load.latest_observation.side_effect = OperationalError(
        "SELECT 1", {}, Exception("connection refused")
    )
    client = _client({DYNAMIC_HORIZON_FORECAST: fitted_task_model}, runtime)

    with caplog.at_level("DEBUG"):
        ready = client.get("/ready")
        predict = client.post("/predict", json={"horizon_hours": 1})

    assert ready.status_code == predict.status_code == 503
    assert ready.json()["status"] == "not_ready"
    assert ready.json()["reason"] == predict.json()["detail"] == "Persistence unavailable"
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 2
    assert all("OperationalError: " in warning for warning in warnings)
    assert all("connection refused [SQL: SELECT 1]" in warning for warning in warnings)
    assert all("\n" not in warning for warning in warnings)
    assert not [record for record in caplog.records if record.exc_info]


def test_task_ready_matches_the_ready_alias(
    fitted_task_model: TaskModel,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    cwa_forecast_df: pd.DataFrame,
) -> None:
    client, _ = _serve_fitted_forecaster(
        fitted_task_model, taipower_raw_df, cwa_obs_df, cwa_forecast_df
    )

    alias = client.get("/ready")
    task = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")

    assert task.status_code == alias.status_code
    assert task.json() == alias.json()


def test_startup_loads_each_task_model_and_health_reports_its_state(
    fitted_task_model: TaskModel, test_repo: TimeSeriesRepository, tmp_path: Path, monkeypatch
) -> None:
    """Startup loads every task model from DATA_DIR; /health reports each version or reason."""
    tasks = deployed_tasks()
    other = replace(tasks[DYNAMIC_HORIZON_FORECAST], task_id="other_forecast")
    monkeypatch.setitem(tasks, other.task_id, other)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    host = model_host_on(test_repo.engine)
    saved = host.versions.store_platform_model(
        other.task_id, declared_for(fitted_task_model, other.task_id)
    )
    activate(host, other.task_id, saved.sha256)

    with TestClient(create_app(repository=test_repo)) as client:
        health = client.get("/health").json()

    assert health["model_loaded"] is False
    assert {task_id: task["model_loaded"] for task_id, task in health["tasks"].items()} == {
        DYNAMIC_HORIZON_FORECAST: False,
        other.task_id: True,
        HIGH_LOAD_ALERT: False,
        ANOMALY_TASK: False,
    }
    assert health["tasks"][other.task_id] == {
        "task_type": "recursive_regression",
        "model_loaded": True,
        "model_sha256": saved.sha256,
        "reason": None,
    }
    assert health["tasks"][DYNAMIC_HORIZON_FORECAST]["model_sha256"] is None
    assert health["tasks"][HIGH_LOAD_ALERT]["reason"] == MODEL_NOT_LOADED_REASON


def test_a_model_that_fails_to_load_is_reported_apart_from_an_untrained_one() -> None:
    """A load failure must not pass for "not trained yet" (#204); its cause is the reason."""
    failed = "Model failed to load: OperationalError: connection refused"
    served = ServedTasks(
        deployed_tasks(),
        {DYNAMIC_HORIZON_FORECAST: LoadFailed(failed)},
        runtime=_fake_runtime(),
        clock=lambda: FRESH_REQUEST_TIME,
    )
    client = TestClient(create_app(served_tasks=served))

    ready = client.get("/ready")
    task_ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")
    predict = client.post("/predict", json={"horizon_hours": 1})
    task_predict = client.post(
        f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict", json={"horizon_hours": 1}
    )
    untrained_ready = client.get(f"/tasks/{HIGH_LOAD_ALERT}/ready")
    untrained_predict = client.post(f"/tasks/{HIGH_LOAD_ALERT}/predict", json={"horizon_hours": 1})

    assert {r.status_code for r in (ready, task_ready, predict, task_predict)} == {503}
    assert ready.json()["reason"] == failed
    assert task_ready.json() == ready.json()
    assert ready.json()["model_loaded"] is False
    assert predict.json()["detail"] == task_predict.json()["detail"] == failed
    assert untrained_ready.status_code == untrained_predict.status_code == 503
    assert untrained_ready.json()["reason"] == MODEL_NOT_LOADED_REASON
    assert untrained_predict.json()["detail"] == MODEL_NOT_LOADED_REASON


def test_startup_fails_when_the_activated_model_is_not_servable(
    test_repo: TimeSeriesRepository, tmp_path: Path, monkeypatch
) -> None:
    """No other model serves instead; the failed attempt is recorded (ADR-0020 §2.4)."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    broken = install_model_double(
        model_host_on(test_repo.engine),
        DYNAMIC_HORIZON_FORECAST,
    )

    with (
        pytest.raises(StartupLoadError, match=broken.sha256),
        TestClient(create_app(repository=test_repo)),
    ):
        pass

    latest = ModelLoadStore(test_repo.engine).latest(DYNAMIC_HORIZON_FORECAST)
    assert latest is not None
    assert (latest.load.model_sha256, latest.load.outcome) == (broken.sha256, LoadOutcome.FAILED)


def _serve_now(repository: TimeSeriesRepository, root: Path, monkeypatch) -> ModelHost:
    """Fresh load and observations at the API's clock, ``root`` as DATA_DIR and repo root."""
    last_hour = datetime(2026, 9, 20, 23, 0)
    monkeypatch.setattr(
        "shiro_mlops.service.api.taiwan_now",
        lambda: pd.Timestamp(last_hour) + pd.Timedelta(minutes=30),
    )
    load, weather = hourly_load_with_weather(24 * 21, last_hour)
    write_derived_load(repository.engine, load)
    repository.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    deployed_tasks()
    (root / "serving").mkdir(parents=True)
    for task_id in deployed_tasks():
        (root / "serving" / f"{task_id}.toml").write_text("auto_train = true\n", "utf-8")
    monkeypatch.setattr(settings, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "DATA_DIR", root / "data")
    return model_host_on(repository.engine)


def test_ready_reports_a_desired_model_that_does_not_serve_and_stays_ready(
    fitted_task_model: TaskModel, test_repo: TimeSeriesRepository, tmp_path: Path, monkeypatch
) -> None:
    """A pin of a SHA-256 that is not stored is rejected; the serving model keeps serving."""
    host = _serve_now(test_repo, tmp_path, monkeypatch)
    serving = host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model).sha256
    activate(host, DYNAMIC_HORIZON_FORECAST, serving)
    missing = "f" * 64
    (settings.serving_dir / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text(
        f'pinned_model = "{missing}"\nauto_train = true\n', "utf-8"
    )

    with TestClient(create_app(repository=test_repo)) as client:
        ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")
        untrained = client.get(f"/tasks/{HIGH_LOAD_ALERT}/ready")

    assert ready.status_code == 200, ready.json()
    assert (ready.json()["desired_sha"], ready.json()["serving_sha"]) == (missing, serving)
    assert untrained.status_code == 503
    assert (untrained.json()["desired_sha"], untrained.json()["serving_sha"]) == (None, None)


def test_ready_tells_an_unreadable_desired_state_from_no_desired_model(
    fitted_task_model: TaskModel, test_repo: TimeSeriesRepository, tmp_path: Path, monkeypatch
) -> None:
    """An invalid desired-state file is reported, and the serving model stays ready."""
    host = _serve_now(test_repo, tmp_path, monkeypatch)
    serving = host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model).sha256
    activate(host, DYNAMIC_HORIZON_FORECAST, serving)
    (settings.serving_dir / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text(
        "auto_train = 1\n", "utf-8"
    )

    with TestClient(create_app(repository=test_repo)) as client:
        ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready")
        untrained = client.get(f"/tasks/{HIGH_LOAD_ALERT}/ready")

    assert ready.status_code == 200, ready.json()
    assert ready.json()["desired_sha"] is None
    assert ready.json()["desired_error"].startswith("ServingStateError: Invalid desired state")
    assert (untrained.json()["desired_sha"], untrained.json()["desired_error"]) == (None, None)


def test_a_new_activation_serves_after_the_next_poll_without_a_restart(
    fitted_task_model: TaskModel, test_repo: TimeSeriesRepository, tmp_path: Path, monkeypatch
) -> None:
    host = _serve_now(test_repo, tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "MODEL_POLL_INTERVAL_SECONDS", 0.05)
    old = host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model).sha256
    activate(host, DYNAMIC_HORIZON_FORECAST, old)
    new = host.versions.store_platform_model(
        DYNAMIC_HORIZON_FORECAST, _another(fitted_task_model)
    ).sha256
    path = f"/tasks/{DYNAMIC_HORIZON_FORECAST}/predict"

    with TestClient(create_app(repository=test_repo)) as client:
        before = client.post(path, json={"horizon_hours": 1}).json()["model_sha256"]
        activate(host, DYNAMIC_HORIZON_FORECAST, new)
        deadline = time.monotonic() + 30
        while (
            client.get("/health").json()["tasks"][DYNAMIC_HORIZON_FORECAST]["model_sha256"] != new
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        after = client.post(path, json={"horizon_hours": 1}).json()["model_sha256"]

    assert (before, after) == (old, new)
    outcomes = [
        (recorded.load.model_sha256, recorded.load.outcome)
        for recorded in ModelLoadStore(test_repo.engine).history(DYNAMIC_HORIZON_FORECAST)
    ]
    assert outcomes == [(old, LoadOutcome.LOADED), (new, LoadOutcome.LOADED)]


def _another(model: TaskModel) -> TaskModel:
    """``model`` with another platform commit: the same predictions, another SHA-256."""
    assert isinstance(model, DeclaredModel)
    provenance = model.declaration.provenance.model_copy(update={"commit": "c" * 40})
    return replace(
        model, declaration=model.declaration.model_copy(update={"provenance": provenance})
    )


def test_startup_builds_one_composition_root_for_explorer_and_served_tasks(
    fitted_task_model: TaskModel, sqlite_engine: Engine, tmp_path: Path, monkeypatch
) -> None:
    """Nothing injected: one engine serves both the Data Explorer and every task read (#230)."""
    latest_hour = datetime(2026, 9, 20, 23, 0)
    write_derived_load(sqlite_engine, derived_hourly_load(1, latest_hour))
    opened: list[Engine] = []

    def open_engine(*_args: object, **_kwargs: object) -> Engine:
        opened.append(sqlite_engine)
        return sqlite_engine

    monkeypatch.setattr("shiro_mlops.data.repository.get_timescale_engine", open_engine)
    monkeypatch.setattr(settings, "DATA_EXPLORER_ENABLED", True)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    host = model_host_on(sqlite_engine)
    activate(
        host,
        DYNAMIC_HORIZON_FORECAST,
        host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model).sha256,
    )

    with TestClient(create_app()) as client:
        status = client.get("/data/status").json()
        ready = client.get(f"/tasks/{DYNAMIC_HORIZON_FORECAST}/ready").json()

    hourly_load = next(item for item in status["datasets"] if item["id"] == "hourly_load")
    assert hourly_load["latest_source_at"] == rfc3339(latest_hour)
    assert ready["reason"].startswith(
        f"Stale load anchor: latest actual load at {latest_hour.isoformat()}"
    )
    assert opened == [sqlite_engine]


def test_health_fails_on_a_model_state_it_does_not_project() -> None:
    """A model state without its own case must not pass for one of the known states."""

    @dataclass(frozen=True)
    class Unprojected:
        pass

    served = ServedTasks(
        deployed_tasks(),
        {DYNAMIC_HORIZON_FORECAST: Unprojected()},
        runtime=_fake_runtime(),
        clock=lambda: FRESH_REQUEST_TIME,
    )
    client = TestClient(create_app(repository=MagicMock(), served_tasks=served))

    with pytest.raises(AssertionError, match="Unprojected"):
        client.get("/health")


def test_ready_fails_on_a_readiness_state_it_does_not_project() -> None:
    """A readiness state without its own case must not pass for one of the known states."""

    @dataclass(frozen=True)
    class Unprojected:
        pass

    served = ServedTasks(
        deployed_tasks(),
        {DYNAMIC_HORIZON_FORECAST: Unprojected()},
        runtime=_fake_runtime(),
        clock=lambda: FRESH_REQUEST_TIME,
    )
    client = TestClient(create_app(repository=MagicMock(), served_tasks=served))

    with pytest.raises(AssertionError, match="Unprojected"):
        client.get("/ready")


def test_openapi_keeps_the_predict_item_contract_for_the_dynamic_horizon_task() -> None:
    """Issue #68 keeps the /predict item contract aligned with the dynamic-horizon task item."""
    expected_fields = {"datetime", "predicted_load_mw", "inputs"}
    schemas = app.openapi()["components"]["schemas"]

    task_response = schemas["DynamicHorizonForecastTaskPredictionResponse"]
    item_ref = task_response["properties"]["predictions"]["items"]["$ref"]
    task_item = schemas[item_ref.rsplit("/", 1)[-1]]

    assert set(schemas["PredictionItem"]["properties"]) == expected_fields
    assert set(schemas["PredictionItem"]["required"]) == expected_fields
    assert set(task_item["required"]) == expected_fields
    assert task_item["properties"] == schemas["PredictionItem"]["properties"]


def _fitted_high_load_alert(
    last_hour: pd.Timestamp, task: TaskDefinition | None = None
) -> tuple[TaskModel, pd.DataFrame]:
    """Train a high-load alert on 35 days, leaving 7 days of full threshold windows."""
    task = task or deployed_tasks()[HIGH_LOAD_ALERT]
    training = require_training(task)
    load, weather = hourly_load_with_weather(24 * 35, last_hour.to_pydatetime())
    data = TrainingData(
        load=load,
        weather=weather[["datetime", *training.weather.fields]],
        validation_start=last_hour + pd.Timedelta(hours=1),
    )
    model = get_task_type(training.task_type).train(training.params, data).model
    return platform_artifact(task, model, data, as_of=last_hour.to_pydatetime()), load


def test_high_load_alert_predicts_each_hour_with_verdict_probability_and_threshold(
    cwa_obs_df: pd.DataFrame, cwa_forecast_df: pd.DataFrame, monkeypatch
) -> None:
    model, load = _fitted_high_load_alert(pd.Timestamp("2026-08-21 23:00"))
    client = _client({HIGH_LOAD_ALERT: model}, _fresh_inputs(load, cwa_obs_df, cwa_forecast_df))

    response = client.post(f"/tasks/{HIGH_LOAD_ALERT}/predict", json={"horizon_hours": 6})

    assert response.status_code == 200
    body = response.json()
    assert body["task_id"] == HIGH_LOAD_ALERT
    assert body["task_type"] == "direct_classification"
    assert body["subject"] == "nationwide"
    predictions = body["predictions"]
    assert [item["datetime"] for item in predictions] == [
        f"2026-08-22 {hour:02d}:00:00" for hour in range(6)
    ]
    for item in predictions:
        assert isinstance(item["is_high_load"], bool)
        assert 0.0 <= item["probability"] <= 1.0
        assert item["is_high_load"] == (item["probability"] >= 0.5)
        assert "predicted_load_mw" not in item
        assert set(item["inputs"]) == {"temperature", "relative_humidity"}
    thresholds = {item["threshold_mw"] for item in predictions}
    assert len(thresholds) == 1
    assert load["load_mw"].min() < thresholds.pop() < load["load_mw"].max()


def test_inputs_list_only_the_weather_fields_the_task_declares_without_changing_the_item(
    cwa_obs_df: pd.DataFrame, cwa_forecast_df: pd.DataFrame, monkeypatch
) -> None:
    """The item keeps the contract's shape; only the inputs object follows weather.fields."""
    tasks = deployed_tasks()
    shipped = tasks[HIGH_LOAD_ALERT]
    temperature_only = replace(
        replace_training(
            shipped, weather=replace(require_training(shipped).weather, fields=("temperature",))
        ),
        task_id="temperature_only_alert",
    )
    monkeypatch.setitem(tasks, temperature_only.task_id, temperature_only)
    model, load = _fitted_high_load_alert(pd.Timestamp("2026-08-21 23:00"), temperature_only)
    client = _client(
        {temperature_only.task_id: model}, _fresh_inputs(load, cwa_obs_df, cwa_forecast_df)
    )

    response = client.post(f"/tasks/{temperature_only.task_id}/predict", json={"horizon_hours": 2})

    assert response.status_code == 200
    for item in response.json()["predictions"]:
        assert set(item) == {"datetime", "is_high_load", "probability", "threshold_mw", "inputs"}
        assert set(item["inputs"]) == {"temperature"}


def test_high_load_alert_refuses_a_stale_load_anchor(
    cwa_obs_df: pd.DataFrame, cwa_forecast_df: pd.DataFrame, monkeypatch
) -> None:
    """A stale load anchor makes both high-load alert and dynamic-horizon prediction return 503."""
    model, load = _fitted_high_load_alert(pd.Timestamp("2026-08-21 12:00"))
    client = _client({HIGH_LOAD_ALERT: model}, _fresh_inputs(load, cwa_obs_df, cwa_forecast_df))

    response = client.post(f"/tasks/{HIGH_LOAD_ALERT}/predict", json={"horizon_hours": 6})

    assert response.status_code == 503
    assert "Stale load anchor" in response.json()["detail"]


def test_high_load_alert_without_threshold_window_history_answers_503(
    cwa_obs_df: pd.DataFrame, cwa_forecast_df: pd.DataFrame, monkeypatch
) -> None:
    """An incomplete threshold window makes predict and ready return 503 rather than 500 or ready."""
    model, load = _fitted_high_load_alert(pd.Timestamp("2026-08-21 23:00"))
    client = _client(
        {HIGH_LOAD_ALERT: model}, _fresh_inputs(load.tail(24 * 20), cwa_obs_df, cwa_forecast_df)
    )

    predicted = client.post(f"/tasks/{HIGH_LOAD_ALERT}/predict", json={"horizon_hours": 6})
    ready = client.get(f"/tasks/{HIGH_LOAD_ALERT}/ready")

    assert predicted.status_code == 503
    assert "672-hour window" in predicted.json()["detail"]
    assert ready.status_code == 503
    assert "672-hour window" in ready.json()["reason"]


# --- Observed-weather task: load_pattern_anomaly -------------------------------------------

ANOMALY_ANCHOR = pd.Timestamp("2026-09-20 23:00")


@pytest.fixture
def serve_anomaly_task(test_repo, monkeypatch) -> Callable[..., TestClient]:
    """A trained anomaly model over a SQLite store holding 21 days of load and observations."""
    hours = 24 * 21
    load, weather = hourly_load_with_weather(hours, ANOMALY_ANCHOR.to_pydatetime())
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    task = override_task_policies(monkeypatch, ANOMALY_TASK, min_training_hours=hours)
    as_of = ANOMALY_ANCHOR + pd.Timedelta(minutes=30)
    model = train_declared(task, task_runtime(test_repo), as_of=as_of)

    def client(request_time: pd.Timestamp = as_of) -> TestClient:
        return _client({ANOMALY_TASK: model}, task_runtime(test_repo), as_of=request_time)

    return client


def test_anomaly_task_scores_the_latest_window_end_hours(serve_anomaly_task) -> None:
    """For observed-weather tasks, horizon_hours selects recent window-end hours back from the load anchor."""
    response = serve_anomaly_task().post(
        f"/tasks/{ANOMALY_TASK}/predict", json={"horizon_hours": 3}
    )

    assert response.status_code == 200
    body = response.json()
    assert {key: body[key] for key in ("status", "task_id", "task_type", "subject", "mode")} == {
        "status": "success",
        "task_id": ANOMALY_TASK,
        "task_type": "unsupervised_reconstruction",
        "subject": "nationwide",
        "mode": "normal",
    }
    items = body["predictions"]
    assert [item["datetime"] for item in items] == [
        "2026-09-20 21:00:00",
        "2026-09-20 22:00:00",
        "2026-09-20 23:00:00",
    ]
    assert all(
        set(item) == {"datetime", "anomaly_score", "is_anomaly", "threshold", "inputs"}
        for item in items
    )
    assert all(item["is_anomaly"] == (item["anomaly_score"] > item["threshold"]) for item in items)
    at_anchor = items[-1]["inputs"]["temperature"]["Taipei"]
    assert at_anchor["source"] == "station_observation"
    assert at_anchor["observed_at"] == "2026-09-20T23:00:00"
    assert at_anchor["dataset_id"] is None


def test_anomaly_task_ready_reports_normal_mode_without_forecasts(serve_anomaly_task) -> None:
    response = serve_anomaly_task().get(f"/tasks/{ANOMALY_TASK}/ready")

    assert response.status_code == 200
    assert response.json()["mode"] == "normal"


def test_anomaly_task_reports_a_database_outage_instead_of_missing_weather(
    serve_anomaly_task, test_repo, monkeypatch
) -> None:
    def unavailable(**_: object) -> pd.DataFrame:
        raise OperationalError("SELECT", {}, Exception("connection refused"))

    monkeypatch.setattr(test_repo.cwa_weather_store, "fetch_cwa_station_observations", unavailable)

    response = serve_anomaly_task().post(
        f"/tasks/{ANOMALY_TASK}/predict", json={"horizon_hours": 1}
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Persistence unavailable"


def test_anomaly_task_answers_503_on_a_stale_load_anchor(serve_anomaly_task) -> None:
    client = serve_anomaly_task(ANOMALY_ANCHOR + pd.Timedelta(hours=3, minutes=1))

    response = client.post(f"/tasks/{ANOMALY_TASK}/predict", json={"horizon_hours": 1})

    assert response.status_code == 503
    assert "Stale load anchor" in response.json()["detail"]


def test_openapi_describes_high_load_alert_items() -> None:
    schemas = app.openapi()["components"]["schemas"]
    task_response = next(
        schema
        for name, schema in schemas.items()
        if name.endswith("TaskPredictionResponse")
        and schema["properties"]["task_type"].get("const") == "direct_classification"
    )
    item_ref = task_response["properties"]["predictions"]["items"]["$ref"]
    item = schemas[item_ref.rsplit("/", 1)[-1]]

    assert {"datetime", "is_high_load", "probability", "threshold_mw"} <= set(item["required"])


def test_openapi_describes_anomaly_predictions_and_horizon_semantics() -> None:
    schemas = app.openapi()["components"]["schemas"]
    response_schema = schemas["LoadPatternAnomalyTaskPredictionResponse"]
    item_ref = response_schema["properties"]["predictions"]["items"]["$ref"]
    item = schemas[item_ref.rsplit("/", 1)[-1]]

    assert set(item["properties"]) == {
        "datetime",
        "anomaly_score",
        "is_anomaly",
        "threshold",
        "inputs",
    }
    task_horizon = schemas["TaskPredictionRequest"]["properties"]["horizon_hours"]["description"]
    assert "observed-weather tasks" in task_horizon
    assert schemas["PredictionRequest"]["properties"]["horizon_hours"]["description"] == (
        "Forecast horizon in hours (1-168)"
    )


def test_openapi_describes_inputs_per_field_and_reference_point() -> None:
    """ADR-0012: each weather field lists the value and source at every weather reference point."""
    schemas = app.openapi()["components"]["schemas"]
    item = schemas["PredictionItem"]

    by_field = item["properties"]["inputs"]["additionalProperties"]
    by_point = by_field["additionalProperties"]
    input_value = schemas[by_point["$ref"].rsplit("/", 1)[-1]]
    assert set(input_value["required"]) == {
        "value",
        "source",
        "dataset_id",
        "issued_at",
        "source_updated_at",
        "observed_at",
    }


def test_task_responses_name_the_output_contract_their_items_follow() -> None:
    """Every task's items come from its output contract, so contracts share one item schema."""
    schemas = app.openapi()["components"]["schemas"]
    items = {
        schema["properties"]["output_contract"]["const"]: schema["properties"]["predictions"][
            "items"
        ]["$ref"]
        for name, schema in schemas.items()
        if name.endswith("TaskPredictionResponse")
    }

    assert set(items) == {"load_curve", "high_load_alert", "anomaly_flag"}
    assert items["load_curve"].endswith("/LoadCurvePredictionItem")


def test_openapi_describes_mode_as_the_forecast_mode_enum() -> None:
    schemas = app.openapi()["components"]["schemas"]
    forecast_mode = "#/components/schemas/ForecastMode"

    task_responses = {
        schema["properties"]["task_id"].get("const"): name
        for name, schema in schemas.items()
        if name.endswith("TaskPredictionResponse")
    }

    assert set(task_responses) == set(deployed_tasks())
    assert schemas["ForecastMode"]["enum"] == ["normal", "degraded"]
    for name in ("PredictionResponse", *task_responses.values()):
        assert schemas[name]["properties"]["mode"]["$ref"] == forecast_mode
        assert "mode" in schemas[name]["required"]
    ready_mode = schemas["ReadyResponse"]["properties"]["mode"]
    assert ready_mode["anyOf"] == [{"$ref": forecast_mode}, {"type": "null"}]
    assert "mode" not in schemas["ReadyResponse"].get("required", [])


def _published_report(task_id: str) -> dict:
    return {
        "task_id": task_id,
        "as_of": "2026-11-30T23:30:00",
        "status": "WARNING",
        "warnings": [{"source": "not_loaded", "detail": "latest failure: boom"}],
        "serving": {
            "sha256": "b" * 64,
            "provenance": "handoff",
            "activation_id": 2,
            "activated_at": "2026-11-29T23:30:00",
            "training_cutoff": "2026-11-15T23:30:00",
            "training_cutoff_age_hours": 360.0,
            "pinned": True,
            "pinned_platform": False,
            "standby_platform_sha256": None,
            "standby_platform_changed": None,
        },
        "evaluations": [
            {
                "target": "serving",
                "sha256": "b" * 64,
                "provenance": "handoff",
                "training_cutoff": "2026-11-15T23:30:00",
                "core_metric": "mape",
                "core_metric_value": 5.0,
                "health_status": "HEALTHY",
                "health_reason": "mape=5 < max_mape=10.0",
                "window_start": "2026-11-17T00:15:00",
                "window_end": "2026-11-30T22:15:00",
                "origins": 311,
                "beats_serving": None,
            }
        ],
        "desired": {
            "pinned_model": "b" * 64,
            "outcome": "in_effect",
            "desired_sha256": "b" * 64,
            "rejection": None,
            "detail": "serves as desired",
        },
        "load": {
            "activation_id": 2,
            "loaded": False,
            "deadline": "2026-11-29T23:40:00",
            "latest_failure": "boom",
        },
        "platform_days_without_win": 0,
        "track_record": None,
    }


def test_monitoring_lists_each_tasks_published_report_and_null_before_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    publish_report(settings.monitoring_dir, _published_report(DYNAMIC_HORIZON_FORECAST))
    client = _client({}, _fake_runtime())

    response = client.get("/monitoring")

    assert response.status_code == 200
    reports = {entry["task_id"]: entry for entry in response.json()["tasks"]}
    assert set(reports) == set(deployed_tasks())
    published = reports[DYNAMIC_HORIZON_FORECAST]["report"]
    assert published["serving"]["pinned"] is True
    assert published["evaluations"][0]["target"] == "serving"
    assert published["warnings"] == [{"source": "not_loaded", "detail": "latest failure: boom"}]
    assert reports[HIGH_LOAD_ALERT] == {"task_id": HIGH_LOAD_ALERT, "report": None, "error": None}


def test_monitoring_passes_on_the_import_states_and_null_for_a_report_made_without_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    import_status = [
        {
            "source_id": "cwa_observation",
            "state": "unreachable",
            "last_verified_at": "2026-11-30T22:15:03",
            "last_error_kind": "listing_failed",
            "unparseable_count": 2,
        },
        {
            "source_id": "taipower_unit_generation",
            "state": "never_imported",
            "last_verified_at": None,
            "last_error_kind": None,
            "unparseable_count": 0,
        },
    ]
    publish_report(
        settings.monitoring_dir,
        {
            **_published_report(DYNAMIC_HORIZON_FORECAST),
            "import_outcome": "failed",
            "import_status": import_status,
        },
    )
    publish_report(settings.monitoring_dir, _published_report(HIGH_LOAD_ALERT))

    entries = _client({}, _fake_runtime()).get("/monitoring").json()["tasks"]

    reports = {entry["task_id"]: entry["report"] for entry in entries}
    assert reports[DYNAMIC_HORIZON_FORECAST]["import_outcome"] == "failed"
    assert reports[DYNAMIC_HORIZON_FORECAST]["import_status"] == import_status
    assert reports[HIGH_LOAD_ALERT]["import_outcome"] is None
    assert reports[HIGH_LOAD_ALERT]["import_status"] is None


def test_an_unreadable_published_report_is_reported_per_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    settings.monitoring_dir.mkdir(parents=True)
    (settings.monitoring_dir / f"{DYNAMIC_HORIZON_FORECAST}.json").write_text("{}", "utf-8")

    entries = _client({}, _fake_runtime()).get("/monitoring").json()["tasks"]

    [broken] = [entry for entry in entries if entry["task_id"] == DYNAMIC_HORIZON_FORECAST]
    assert broken["report"] is None
    assert "task_id" in broken["error"]
