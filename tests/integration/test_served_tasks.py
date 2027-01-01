"""The API process's deployed tasks: model state, readiness and prediction through one module."""

import errno
import os
import shutil
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from shiro_mlops.contracts.task_type import TaskModel
from shiro_mlops.core.config import settings
from shiro_mlops.core.constants import MAX_HORIZON_HOURS
from shiro_mlops.data.activation_store import ActivationStore, RecordedActivation
from shiro_mlops.data.cwa_client import CWAForecastRelease, CWATownshipForecast
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.model_load_store import LoadOutcome, ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.ml_tasks.artifact import DeclaredModel
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, UnknownTaskError, deployed_task
from shiro_mlops.ml_tasks.model_store import model_directory_sha256
from shiro_mlops.ml_tasks.runner import InputsUnavailable, Ready, TaskRuntime
from shiro_mlops.ml_tasks.serving_state import ServingStateError
from shiro_mlops.service.served_tasks import (
    PERSISTENCE_UNAVAILABLE_REASON,
    Failed,
    Loaded,
    LoadFailed,
    ServedModel,
    ServedReadiness,
    ServedTasks,
    ServingFailedError,
    ServingUnavailableError,
    StartupLoadError,
    Untrained,
)
from tests.helpers import (
    ModelHost,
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


def _load(
    host: ModelHost, repository: TimeSeriesRepository, loads: ModelLoadStore | None = None
) -> ServedTasks:
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    return ServedTasks.load(
        {task.task_id: task},
        host.versions,
        loads=loads or ModelLoadStore(repository.engine),
        runtime=task_runtime(repository),
        clock=lambda: FRESH_AS_OF,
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
    outcome = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3).outcome

    assert readiness == Ready(ForecastMode.DEGRADED)
    assert outcome.mode == "degraded"
    assert outcome.predictions["datetime"].tolist() == list(
        pd.date_range(LAST_HOUR + pd.Timedelta(hours=1), periods=3, freq="h")
    )


def test_startup_loads_the_model_the_newest_activation_names(
    model_host: ModelHost, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Another stored model, even one saved later, does not serve without an activation (#478)."""
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    active = model_host.versions.store_platform_model(task.task_id, fitted_task_model)
    activate(model_host, task.task_id, active.sha256)
    unactivated_model_double(model_host, task.task_id)

    state = _load(model_host, serving_repo).served_models()[task.task_id].state

    assert isinstance(state, Loaded)
    assert (
        state.sha256 == active.sha256 == model_host.versions.snapshot(task.task_id).serving_sha256
    )


def test_an_untrained_task_is_not_ready_and_refuses_to_predict(
    model_host: ModelHost, serving_repo: TimeSeriesRepository
) -> None:
    served = _load(model_host, serving_repo)

    readiness = served.readiness(DYNAMIC_HORIZON_FORECAST)
    with pytest.raises(ServingUnavailableError, match=UNTRAINED_REASON):
        served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)

    assert readiness == Untrained()
    model = served.served_models()[DYNAMIC_HORIZON_FORECAST]
    assert model == ServedModel(
        require_training(deployed_task(DYNAMIC_HORIZON_FORECAST)).task_type, Untrained()
    )
    assert model.state.reason == UNTRAINED_REASON


def test_unreadable_activations_leave_only_their_own_task_unserved(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load failure must not pass for "not trained yet" (#204) nor stop other tasks loading."""
    broken = deployed_task(DYNAMIC_HORIZON_FORECAST)
    other = replace(broken, task_id="other_forecast")
    saved = model_host.versions.store_platform_model(
        other.task_id, declared_for(fitted_task_model, other.task_id)
    )
    activate(model_host, other.task_id, saved.sha256)
    read = ActivationStore.latest

    def refuse_the_broken_task(store: ActivationStore, task_id: str) -> RecordedActivation | None:
        if task_id == broken.task_id:
            raise OperationalError("SELECT", {}, Exception("connection refused"))
        return read(store, task_id)

    monkeypatch.setattr(ActivationStore, "latest", refuse_the_broken_task)

    served = ServedTasks.load(
        {broken.task_id: broken, other.task_id: other},
        model_host.versions,
        loads=ModelLoadStore(sqlite_engine),
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    failed = "Model failed to load: OperationalError: "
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
    model_host: ModelHost, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Editing the lags in ``[training.params]`` no longer refuses the model (ADR-0019 §2.5)."""
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    saved = model_host.versions.store_platform_model(shipped.task_id, fitted_task_model)
    activate(model_host, shipped.task_id, saved.sha256)
    edited = replace_training(
        shipped, params=require_training(shipped).params.model_copy(update={"lags": [1]})
    )

    served = ServedTasks.load(
        {edited.task_id: edited},
        model_host.versions,
        loads=ModelLoadStore(serving_repo.engine),
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    state = served.served_models()[edited.task_id].state
    assert isinstance(state, Loaded)
    assert state.sha256 == saved.sha256
    assert served.readiness(edited.task_id) == Ready(ForecastMode.DEGRADED)
    assert len(served.predict(edited.task_id, horizon_hours=3).outcome.predictions) == 3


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
    outcome = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3).outcome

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
    model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    served = _load(model_host, test_repo)

    assert served.task(DYNAMIC_HORIZON_FORECAST).task_id == DYNAMIC_HORIZON_FORECAST
    for call in (
        lambda: served.task("no_such_task"),
        lambda: served.readiness("no_such_task"),
        lambda: served.predict("no_such_task", horizon_hours=1),
    ):
        with pytest.raises(UnknownTaskError, match="no_such_task"):
            call()


def _another(model: TaskModel) -> TaskModel:
    """``model`` with another platform commit: the same predictions, another SHA-256."""
    assert isinstance(model, DeclaredModel)
    provenance = model.declaration.provenance.model_copy(update={"commit": "c" * 40})
    return replace(
        model, declaration=model.declaration.model_copy(update={"provenance": provenance})
    )


def _outcomes(loads: ModelLoadStore) -> list[tuple[str, LoadOutcome]]:
    return [
        (recorded.load.model_sha256, recorded.load.outcome)
        for recorded in loads.history(DYNAMIC_HORIZON_FORECAST)
    ]


def test_startup_records_the_load_of_the_activated_model(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    saved = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, saved.sha256)
    loads = ModelLoadStore(sqlite_engine)

    _load(model_host, serving_repo, loads)

    [recorded] = loads.history(DYNAMIC_HORIZON_FORECAST)
    activation = ActivationStore(sqlite_engine).latest(DYNAMIC_HORIZON_FORECAST)
    assert activation is not None
    assert recorded.load.outcome is LoadOutcome.LOADED
    assert recorded.load.model_sha256 == saved.sha256
    assert recorded.load.activation_id == activation.id


def test_a_new_activation_serves_after_the_next_refresh_without_a_restart(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    old = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, old.sha256)
    loads = ModelLoadStore(sqlite_engine)
    served = _load(model_host, serving_repo, loads)
    new = model_host.versions.store_platform_model(
        DYNAMIC_HORIZON_FORECAST, _another(fitted_task_model)
    )
    activate(model_host, DYNAMIC_HORIZON_FORECAST, new.sha256)

    before = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)
    served.refresh()
    after = served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=3)
    served.refresh()

    assert (before.model_sha256, after.model_sha256) == (old.sha256, new.sha256)
    assert _outcomes(loads) == [
        (old.sha256, LoadOutcome.LOADED),
        (new.sha256, LoadOutcome.LOADED),
    ]


def test_a_first_activation_serves_a_task_that_started_untrained(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    served = _load(model_host, serving_repo, ModelLoadStore(sqlite_engine))
    saved = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, saved.sha256)

    served.refresh()

    assert served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=1).model_sha256 == saved.sha256


def test_an_unservable_new_model_leaves_the_old_one_serving_and_is_recorded_once(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    old = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, old.sha256)
    loads = ModelLoadStore(sqlite_engine)
    served = _load(model_host, serving_repo, loads)
    broken = install_model_double(model_host)

    served.refresh()
    served.refresh()

    assert served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=1).model_sha256 == old.sha256
    assert _outcomes(loads) == [
        (old.sha256, LoadOutcome.LOADED),
        (broken.sha256, LoadOutcome.FAILED),
    ]
    latest = loads.latest(DYNAMIC_HORIZON_FORECAST)
    assert latest is not None
    assert latest.load.reason is not None
    assert latest.load.reason.startswith("not servable: servability-")


def test_a_model_stored_after_its_activation_loads_on_a_later_refresh(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    """Each refresh retries; only a changed reason or the retry that succeeds is recorded."""
    loads = ModelLoadStore(sqlite_engine)
    served = _load(model_host, serving_repo, loads)
    sha256 = model_host.versions.store_platform_model(
        DYNAMIC_HORIZON_FORECAST, fitted_task_model
    ).sha256
    stored = settings.models_dir / DYNAMIC_HORIZON_FORECAST / sha256
    aside = stored.with_name("aside")
    stored.rename(aside)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, sha256)

    served.refresh()
    served.refresh()
    aside.rename(stored)
    served.refresh()

    assert _outcomes(loads) == [(sha256, LoadOutcome.FAILED), (sha256, LoadOutcome.LOADED)]
    assert served.predict(DYNAMIC_HORIZON_FORECAST, horizon_hours=1).model_sha256 == sha256


def test_startup_fails_when_the_newest_activation_names_an_unservable_model(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    """No other model is served instead, not even the one activated before (ADR-0020 §2.4)."""
    activate(
        model_host,
        DYNAMIC_HORIZON_FORECAST,
        model_host.versions.store_platform_model(
            DYNAMIC_HORIZON_FORECAST, fitted_task_model
        ).sha256,
    )
    broken = install_model_double(model_host)
    loads = ModelLoadStore(sqlite_engine)

    with pytest.raises(StartupLoadError, match=f"{DYNAMIC_HORIZON_FORECAST}: {broken.sha256}"):
        _load(model_host, serving_repo, loads)

    assert _outcomes(loads) == [(broken.sha256, LoadOutcome.FAILED)]


def _make_unreadable(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Refuse to look into ``directory`` as missing permissions do, even for root users."""

    def refusing(read: Callable[[Path], object]) -> Callable[[Path], object]:
        def refuse(path: Path) -> object:
            if path.is_relative_to(directory):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
            return read(path)

        return refuse

    for name in ("is_dir", "iterdir"):
        monkeypatch.setattr(Path, name, refusing(getattr(Path, name)))


def _drop_gate_verdicts(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE gate_verdict"))


def test_startup_fails_when_the_activated_models_directory_cannot_be_read(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The activation was read, so this is a failed load, not an unreadable activation."""
    saved = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, saved.sha256)
    loads = ModelLoadStore(sqlite_engine)
    _make_unreadable(monkeypatch, settings.models_dir / DYNAMIC_HORIZON_FORECAST)

    with pytest.raises(StartupLoadError, match=f"{saved.sha256}: PermissionError: "):
        _load(model_host, serving_repo, loads)

    assert _outcomes(loads) == [(saved.sha256, LoadOutcome.FAILED)]


def test_unreadable_gate_verdicts_stop_neither_startup_nor_a_hot_swap(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    """Only the newest activation says which model serves; no verdict is needed to load it."""
    old = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    new = model_host.versions.store_platform_model(
        DYNAMIC_HORIZON_FORECAST, _another(fitted_task_model)
    )
    activate(model_host, DYNAMIC_HORIZON_FORECAST, old.sha256)
    _drop_gate_verdicts(sqlite_engine)
    loads = ModelLoadStore(sqlite_engine)

    served = _load(model_host, serving_repo, loads)
    started_with = served.served_models()[DYNAMIC_HORIZON_FORECAST].state
    activate(model_host, DYNAMIC_HORIZON_FORECAST, new.sha256)
    served.refresh()
    swapped_to = served.served_models()[DYNAMIC_HORIZON_FORECAST].state

    assert isinstance(started_with, Loaded) and isinstance(swapped_to, Loaded)
    assert (started_with.sha256, swapped_to.sha256) == (old.sha256, new.sha256)
    assert _outcomes(loads) == [
        (old.sha256, LoadOutcome.LOADED),
        (new.sha256, LoadOutcome.LOADED),
    ]


def test_an_idle_poll_reads_only_the_newest_activation(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It runs every 30 seconds: no verdict, no directory and no activation history is read."""
    saved = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, saved.sha256)
    served = _load(model_host, serving_repo)
    _drop_gate_verdicts(sqlite_engine)
    _make_unreadable(monkeypatch, settings.DATA_DIR)
    statements: list[str] = []
    event.listen(
        sqlite_engine,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_rest: statements.append(statement),
    )

    with caplog.at_level("INFO", logger="shiro_mlops.service.served_tasks"):
        served.refresh()

    assert caplog.records == []
    [statement] = statements
    assert "FROM activation" in statement
    assert "LIMIT" in statement


def test_a_missing_or_damaged_model_is_recorded_with_its_reason(
    model_host: ModelHost, serving_repo: TimeSeriesRepository, sqlite_engine: Engine
) -> None:
    """The reasons data-contracts.md §3.9 gives for ``model_load``."""
    loads = ModelLoadStore(sqlite_engine)
    served = _load(model_host, serving_repo, loads)
    saved = install_model_double(model_host)
    (saved.directory / "model.txt").write_text("tampered", encoding="utf-8")
    tampered_sha256 = model_directory_sha256(saved.directory)
    served.refresh()
    shutil.rmtree(saved.directory)
    served.refresh()

    damaged, missing = [r.load.reason for r in loads.history(DYNAMIC_HORIZON_FORECAST)]

    assert damaged == (
        "not servable: servability-sha256-mismatch at <artifact>: "
        f"directory hash is {tampered_sha256}, expected {saved.sha256}"
    )
    assert missing == f"model {saved.sha256} is not stored in {saved.directory.parent}"


def test_a_prediction_during_a_swap_uses_the_whole_old_model(
    model_host: ModelHost,
    serving_repo: TimeSeriesRepository,
    fitted_task_model: TaskModel,
    sqlite_engine: Engine,
) -> None:
    """A request started before the swap finishes on the old model and reports its SHA-256."""
    old = model_host.versions.store_platform_model(DYNAMIC_HORIZON_FORECAST, fitted_task_model)
    activate(model_host, DYNAMIC_HORIZON_FORECAST, old.sha256)
    reading, release = threading.Event(), threading.Event()
    runtime = task_runtime(serving_repo)
    store = runtime.hourly_actual_load

    def held_latest_observation(*args: object, **kwargs: object) -> object:
        reading.set()
        release.wait(timeout=30)
        return store.latest_observation(*args, **kwargs)  # type: ignore[arg-type]

    held = MagicMock(wraps=store)
    held.latest_observation.side_effect = held_latest_observation
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    served = ServedTasks.load(
        {task.task_id: task},
        model_host.versions,
        loads=ModelLoadStore(sqlite_engine),
        runtime=replace(runtime, hourly_actual_load=held),
        clock=lambda: FRESH_AS_OF,
    )
    new = model_host.versions.store_platform_model(task.task_id, _another(fitted_task_model))
    activate(model_host, task.task_id, new.sha256)

    with ThreadPoolExecutor(max_workers=1) as pool:
        during = pool.submit(served.predict, task.task_id, horizon_hours=3)
        assert reading.wait(timeout=30)
        served.refresh()
        release.set()
        result = during.result(timeout=60)

    assert result.model_sha256 == old.sha256
    assert len(result.outcome.predictions) == 3
    assert served.predict(task.task_id, horizon_hours=3).model_sha256 == new.sha256


def test_readiness_reports_the_desired_and_the_serving_sha256(
    serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """A desired model that does not serve leaves the readiness state as it is."""
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    served = ServedTasks(
        {task.task_id: task},
        {task.task_id: Loaded(fitted_task_model, "a" * 64)},
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
        desired=lambda _task: "b" * 64,
    )

    report = served.readiness_report(task.task_id)

    assert report == ServedReadiness(
        Ready(ForecastMode.DEGRADED), serving_sha256="a" * 64, desired_sha256="b" * 64
    )


def test_an_unreadable_desired_state_reports_no_desired_sha256(
    serving_repo: TimeSeriesRepository, caplog: pytest.LogCaptureFixture
) -> None:
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)

    def unreadable(_task: TaskDefinition) -> str:
        raise ServingStateError("Cannot read desired state serving/x.toml")

    served = ServedTasks(
        {task.task_id: task},
        {},
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
        desired=unreadable,
    )

    with caplog.at_level("WARNING", logger="shiro_mlops.service.served_tasks"):
        report = served.readiness_report(task.task_id)

    assert report == ServedReadiness(
        Untrained(),
        serving_sha256=None,
        desired_sha256=None,
        desired_error="ServingStateError: Cannot read desired state serving/x.toml",
    )
    assert "Cannot read desired state" in caplog.text


def test_unreachable_persistence_reports_the_fixed_reason_as_the_desired_error(
    serving_repo: TimeSeriesRepository,
) -> None:
    """Without a pin the desired model is read from the records: the database error stays in the log."""
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)

    def unreachable(_task: TaskDefinition) -> str:
        raise OperationalError("SELECT 1", {}, Exception("could not connect to db-host"))

    served = ServedTasks(
        {task.task_id: task},
        {},
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
        desired=unreachable,
    )

    report = served.readiness_report(task.task_id)

    assert (report.desired_sha256, report.desired_error) == (None, PERSISTENCE_UNAVAILABLE_REASON)


def test_no_desired_model_is_not_an_error(serving_repo: TimeSeriesRepository) -> None:
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    served = ServedTasks(
        {task.task_id: task},
        {},
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
        desired=lambda _task: None,
    )

    report = served.readiness_report(task.task_id)

    assert (report.desired_sha256, report.desired_error) == (None, None)


def test_a_task_without_training_serves_its_activated_model_under_the_declared_task_type(
    model_host: ModelHost, serving_repo: TimeSeriesRepository, fitted_task_model: TaskModel
) -> None:
    """Only a pin serves such a task (ADR-0020 §2.5), so its model's declaration names the type."""
    task = replace(deployed_task(DYNAMIC_HORIZON_FORECAST), training=None)
    saved = model_host.versions.store_platform_model(task.task_id, fitted_task_model)
    activate(model_host, task.task_id, saved.sha256)
    unserved = replace(task, task_id="unserved_forecast")

    served = ServedTasks.load(
        {task.task_id: task, unserved.task_id: unserved},
        model_host.versions,
        loads=ModelLoadStore(serving_repo.engine),
        runtime=task_runtime(serving_repo),
        clock=lambda: FRESH_AS_OF,
    )

    models = served.served_models()
    assert models[task.task_id].task_type == "recursive_regression"
    assert isinstance(models[task.task_id].state, Loaded)
    assert models[unserved.task_id] == ServedModel(None, Untrained())
    assert len(served.predict(task.task_id, horizon_hours=3).outcome.predictions) == 3
