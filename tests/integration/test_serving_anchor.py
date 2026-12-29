"""``ServingAnchor`` over a SQLite repository: a forecast time, its load anchor and what serving reads from it."""

from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock

import pandas as pd
import pytest

from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.tasks.artifact import read_artifact, task_serving_inputs
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.runner import (
    InsufficientLoadHistoryError,
    MissingLoadHistoryError,
    ServingAnchor,
    StaleLoadAnchorError,
    TaskRuntime,
    WeatherUnavailableError,
    predict_prepared,
)
from tests.helpers import (
    FIXTURES_DIR,
    canonical_observation_batch,
    hourly_load_with_weather,
    task_runtime,
    write_derived_load,
)

NEWEST_LOAD = datetime(2026, 9, 20, 22, 0)
LOAD_ANCHOR = pd.Timestamp(NEWEST_LOAD)
HOURS = 24 * 9
MAX_LAG_HOURS = 3


@pytest.fixture
def task() -> TaskDefinition:
    return replace(
        deployed_task(DYNAMIC_HORIZON_FORECAST), stale_anchor_max_lag_hours=MAX_LAG_HOURS
    )


@pytest.fixture
def anomaly_task() -> TaskDefinition:
    return deployed_task("load_pattern_anomaly")


@pytest.fixture
def runtime(test_repo: TimeSeriesRepository) -> TaskRuntime:
    """Nine days of hourly load and Taipei observations, both ending at ``NEWEST_LOAD``."""
    load, weather = hourly_load_with_weather(HOURS, NEWEST_LOAD)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return task_runtime(test_repo)


# --- 負載起點 ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "as_of",
    [
        pytest.param(datetime(2026, 9, 20, 22, 15), id="same hour"),
        pytest.param(datetime(2026, 9, 20, 23, 15), id="one hour behind"),
        pytest.param(datetime(2026, 9, 21, 1, 0), id="exactly the allowed lag"),
    ],
)
def test_the_newest_load_hour_within_the_allowed_lag_is_the_load_anchor(
    task: TaskDefinition, runtime: TaskRuntime, as_of: datetime
) -> None:
    assert ServingAnchor.resolve(task, runtime, as_of=as_of).load_anchor == LOAD_ANCHOR


def test_a_load_anchor_past_the_allowed_lag_is_refused(
    task: TaskDefinition, runtime: TaskRuntime
) -> None:
    with pytest.raises(StaleLoadAnchorError) as refusal:
        ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 21, 1, 1))

    assert str(refusal.value) == (
        "Stale load anchor: latest actual load at 2026-09-20T22:00:00 lags request time "
        "2026-09-21T01:01:00 by more than 3 hours."
    )


def test_a_forecast_time_without_any_load_is_refused(
    task: TaskDefinition, test_repo: TimeSeriesRepository
) -> None:
    with pytest.raises(MissingLoadHistoryError) as refusal:
        ServingAnchor.resolve(task, task_runtime(test_repo), as_of=datetime(2026, 9, 20, 22, 15))

    assert str(refusal.value) == (
        "No persisted nationwide load history at or before 2026-09-20T22:15:00."
    )


def test_load_written_after_the_forecast_time_is_not_known(
    task: TaskDefinition, runtime: TaskRuntime, test_repo: TimeSeriesRepository
) -> None:
    """The 23:00 load is written at 00:05, so 23:15 still starts from 22:00 and 00:15 does not."""
    late = pd.DataFrame({"datetime": [datetime(2026, 9, 20, 23, 0)], "load_mw": [31000.0]})
    HourlyActualLoadStore(test_repo.engine, clock=lambda: datetime(2026, 9, 21, 0, 5)).write(late)

    before = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 20, 23, 15))
    after = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 21, 0, 15))

    assert before.load_anchor == LOAD_ANCHOR
    assert after.load_anchor == pd.Timestamp("2026-09-20 23:00")


# --- 時數與提前時數 ------------------------------------------------------------------------


def test_hours_through_a_target_count_from_the_load_anchor(
    task: TaskDefinition, runtime: TaskRuntime
) -> None:
    at = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 20, 23, 15))

    assert at.hours_through(pd.Timestamp("2026-09-20 23:00")) == 1
    assert at.hours_through(pd.Timestamp("2026-09-21 23:00")) == 25


@pytest.mark.parametrize(
    ("as_of", "last_lead_hour"),
    [
        pytest.param(datetime(2026, 9, 20, 22, 15), 168, id="same hour"),
        pytest.param(datetime(2026, 9, 20, 23, 15), 167, id="one hour behind"),
        pytest.param(datetime(2026, 9, 21, 0, 45), 166, id="two hours behind"),
    ],
)
def test_the_last_lead_hour_loses_the_hours_the_load_anchor_is_behind(
    task: TaskDefinition, runtime: TaskRuntime, as_of: datetime, last_lead_hour: int
) -> None:
    at = ServingAnchor.resolve(task, runtime, as_of=as_of)

    assert at.last_lead_hour(168) == last_lead_hour


# --- 讀取與準備輸入 ------------------------------------------------------------------------


def test_load_history_spans_the_lookback_through_the_load_anchor_as_known_then(
    task: TaskDefinition, runtime: TaskRuntime, test_repo: TimeSeriesRepository
) -> None:
    late = pd.DataFrame({"datetime": [datetime(2026, 9, 20, 23, 0)], "load_mw": [31000.0]})
    HourlyActualLoadStore(test_repo.engine, clock=lambda: datetime(2026, 9, 21, 0, 5)).write(late)
    at = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 20, 23, 15))

    history = at.load_history(3)

    assert history["datetime"].tolist() == [
        pd.Timestamp(f"2026-09-20 {hour}:00") for hour in (19, 20, 21, 22)
    ]
    assert set(history["subject"]) == {"nationwide"}
    assert history["load_mw"].notna().all()


def test_forecast_inputs_are_prepared_without_a_model_for_the_hours_after_the_load_anchor(
    task: TaskDefinition, runtime: TaskRuntime
) -> None:
    at = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 20, 23, 15))

    prepared = at.prepare(task_serving_inputs(task), horizon_hours=2)

    assert prepared.inputs == task_serving_inputs(task)
    assert prepared.data.anchor == LOAD_ANCHOR
    assert prepared.data.horizon_hours == 2
    assert len(prepared.data.load_history) == task_serving_inputs(task).requirements.lookback_hours
    assert prepared.weather.dataframe["datetime"].tolist() == [
        pd.Timestamp("2026-09-20 23:00"),
        pd.Timestamp("2026-09-21 00:00"),
    ]


def test_observed_inputs_are_prepared_from_weather_up_to_the_load_anchor(
    anomaly_task: TaskDefinition, runtime: TaskRuntime
) -> None:
    at = ServingAnchor.resolve(anomaly_task, runtime, as_of=datetime(2026, 9, 20, 23, 15))

    prepared = at.prepare(task_serving_inputs(anomaly_task), horizon_hours=1)

    assert prepared.data.horizon_hours == 1
    assert prepared.weather.dataframe["datetime"].max() == LOAD_ANCHOR


def test_a_load_shortfall_is_refused_before_reading_weather(
    task: TaskDefinition, test_repo: TimeSeriesRepository
) -> None:
    load, _ = hourly_load_with_weather(HOURS, NEWEST_LOAD)
    gap = LOAD_ANCHOR - pd.Timedelta(hours=1)
    write_derived_load(test_repo.engine, load[load["datetime"] != gap])
    weather_store = Mock(spec=CWAWeatherStore)
    runtime = replace(task_runtime(test_repo), cwa_weather=weather_store)
    at = ServingAnchor.resolve(task, runtime, as_of=datetime(2026, 9, 20, 22, 15))

    with pytest.raises(InsufficientLoadHistoryError, match="Only 167 nationwide load hours"):
        at.prepare(task_serving_inputs(task), horizon_hours=168)

    assert weather_store.mock_calls == []


def test_missing_weather_refuses_to_prepare(
    anomaly_task: TaskDefinition, test_repo: TimeSeriesRepository
) -> None:
    load, _ = hourly_load_with_weather(HOURS, NEWEST_LOAD)
    write_derived_load(test_repo.engine, load)
    at = ServingAnchor.resolve(
        anomaly_task, task_runtime(test_repo), as_of=datetime(2026, 9, 20, 22, 15)
    )

    with pytest.raises(WeatherUnavailableError, match="No observed weather at Taipei"):
        at.prepare(task_serving_inputs(anomaly_task), horizon_hours=1)


def test_a_model_declaring_other_inputs_cannot_predict_on_the_prepared_ones(
    anomaly_task: TaskDefinition, runtime: TaskRuntime
) -> None:
    model = read_artifact(FIXTURES_DIR / "artifacts" / "unsupervised_reconstruction" / "format_v1")
    inputs = task_serving_inputs(anomaly_task)
    other = replace(inputs, weather=replace(inputs.weather, fields=("temperature",)))
    at = ServingAnchor.resolve(anomaly_task, runtime, as_of=datetime(2026, 9, 20, 22, 15))

    assert not predict_prepared(model, at.prepare(inputs, horizon_hours=1)).predictions.empty
    with pytest.raises(ValueError, match="declares other inputs"):
        predict_prepared(model, at.prepare(other, horizon_hours=1))
