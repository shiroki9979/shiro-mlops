"""Offline unit tests for lab.backtest (public seam: rolling_origin_backtest, screen_origins, BacktestReport).

The source database comes from ``lab/tests/sources.py``: rows carry the knowledge times
the platform gives them, so an origin at HH:15 knows load through HH-1:00.
"""

import math
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
from lab.backtest import (
    BacktestMode,
    BacktestReport,
    OriginRejectedError,
    origin_runs,
    recursive_regression_params,
    rolling_origin_backtest,
    screen_origins,
    split_search_and_eval_origins,
    target_hours,
    training_row_count,
    verify_non_overlapping_target_windows,
)
from lab.tests.sources import (
    HOURS,
    LAST_HOUR,
    build_source,
    fast_backtest_task,
    runtime_over,
)
from pydantic import BaseModel
from shiro_mlops.contracts.task_type import TrainingData
from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.ml_tasks.artifact import platform_artifact
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.prediction_inputs import (
    InsufficientLoadHistoryError,
    WeatherUnavailableError,
)
from shiro_mlops.ml_tasks.runner import (
    MissingLoadHistoryError,
    StaleLoadAnchorError,
    TaskRuntime,
    fit_task,
    load_training_data,
    predict_task,
)
from sqlalchemy import create_engine
from tests.helpers import hourly_load_with_weather

HORIZON_HOURS = 6
ORIGIN_1 = pd.Timestamp("2026-09-19 12:15:00")
ORIGIN_2 = pd.Timestamp("2026-09-20 12:15:00")
# 09-19 18:00 與 09-20 00:00 兩版預報缺發：此起點已知的最新版是 09-19 12:00，超過 7 小時。
DEGRADED_ORIGIN = pd.Timestamp("2026-09-20 03:15:00")


@pytest.fixture(scope="module")
def fast_task() -> TaskDefinition:
    return fast_backtest_task()


@pytest.fixture(scope="module")
def source_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("source") / "source.db"
    build_source(path)
    return path


@pytest.fixture(scope="module")
def runtime(source_path: Path) -> TaskRuntime:
    return runtime_over(source_path)


@pytest.fixture(scope="module")
def data(fast_task: TaskDefinition, runtime: TaskRuntime) -> TrainingData:
    return load_training_data(fast_task, runtime, as_of=LAST_HOUR)


def test_the_standard_backtest_reports_its_mode_and_each_origins_forecast_mode(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    report = rolling_origin_backtest(
        fast_task, data, [ORIGIN_1, ORIGIN_2], HORIZON_HOURS, runtime=runtime
    )

    assert report.backtest_mode is BacktestMode.STANDARD
    assert report.forecast_modes == {ORIGIN_1: ForecastMode.NORMAL, ORIGIN_2: ForecastMode.NORMAL}
    assert report.origins == (ORIGIN_1, ORIGIN_2)
    assert report.min_history_hours == 24 * 9
    assert report.min_history_overridden is False
    assert report.params == require_training(fast_task).params
    assert list(report.mape_by_horizon) == list(range(1, HORIZON_HOURS + 1))
    assert all(len(forecast) == HORIZON_HOURS for forecast in report.predictions.values())


def test_load_hours_and_forecast_versions_written_after_the_origin_do_not_change_its_forecast(
    fast_task: TaskDefinition, runtime: TaskRuntime, tmp_path: Path
) -> None:
    """ADR-0018 §2.1: every input known after T, even an hour or version dated before T, stays unknown."""
    changed = build_source(tmp_path / "changed.db", changed_after=ORIGIN_1)

    def forecast(source: TaskRuntime) -> tuple[float, ...]:
        data = load_training_data(fast_task, source, as_of=LAST_HOUR)
        report = rolling_origin_backtest(fast_task, data, [ORIGIN_1], HORIZON_HOURS, runtime=source)
        return report.predictions[ORIGIN_1]

    # 12:00 的負載與 12:00 發布的預報都在 T（12:15）之後才寫入；改動它們不得影響 T 的預報。
    assert forecast(changed) == pytest.approx(forecast(runtime), abs=1e-9)


def test_lead_times_count_from_the_origin_when_the_load_anchor_lags_it(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    """At 12:15 the newest known hour is 11:00; lead 1 is still 13:00, the hour after the one holding T."""
    report = rolling_origin_backtest(fast_task, data, [ORIGIN_1], HORIZON_HOURS, runtime=runtime)

    anchor = pd.Timestamp("2026-09-19 11:00")
    through_anchor = TrainingData(
        load=data.load[data.load["datetime"] <= anchor].reset_index(drop=True),
        weather=data.weather[data.weather["datetime"] <= anchor].reset_index(drop=True),
        validation_start=anchor + pd.Timedelta(hours=1),
    )
    trained = fit_task(fast_task, through_anchor)
    served = predict_task(
        fast_task,
        platform_artifact(fast_task, trained.model, through_anchor, as_of=anchor),
        runtime,
        as_of=ORIGIN_1.to_pydatetime(),
        horizon_hours=HORIZON_HOURS + 1,
    )
    assert served.load_anchor == anchor
    at_lead = served.predictions.set_index("datetime")["predicted_load_mw"]
    assert list(target_hours(ORIGIN_1, HORIZON_HOURS)) == list(
        pd.date_range("2026-09-19 13:00", periods=HORIZON_HOURS, freq="h")
    )
    assert report.predictions[ORIGIN_1] == pytest.approx(
        tuple(at_lead.loc[target_hours(ORIGIN_1, HORIZON_HOURS)]), abs=1e-9
    )


def test_lead_hours_serving_cannot_reach_are_still_predicted(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    """At 12:15 the load anchor is 11:00, so serving's 168 hours end at lead 167."""
    next_week = data.load.assign(datetime=data.load["datetime"] + pd.Timedelta(days=7))
    unseen = next_week[next_week["datetime"] > LAST_HOUR]
    through_lead_168 = replace(data, load=pd.concat([data.load, unseen], ignore_index=True))

    report = rolling_origin_backtest(fast_task, through_lead_168, [ORIGIN_1], 168, runtime=runtime)

    predicted = report.predictions[ORIGIN_1]
    assert len(predicted) == 168
    assert math.isfinite(predicted[-1])


def test_a_missing_forecast_falls_back_and_the_report_marks_the_origin_degraded(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    report = rolling_origin_backtest(
        fast_task, data, [DEGRADED_ORIGIN, ORIGIN_2], HORIZON_HOURS, runtime=runtime
    )

    assert report.forecast_modes == {
        DEGRADED_ORIGIN: ForecastMode.DEGRADED,
        ORIGIN_2: ForecastMode.NORMAL,
    }
    assert len(report.predictions[DEGRADED_ORIGIN]) == HORIZON_HOURS


def test_an_origin_off_the_issue_schedule_is_rejected(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    with pytest.raises(ValueError, match="15 minutes past an hour.*2026-09-19T12:00:00"):
        rolling_origin_backtest(
            fast_task, data, [pd.Timestamp("2026-09-19 12:00")], HORIZON_HOURS, runtime=runtime
        )


def test_screening_offers_standard_origins_only_once_a_forecast_version_is_stored(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    screening = screen_origins(fast_task, data, HORIZON_HOURS, runtime=runtime)

    # 最低累積 216 小時：錨點 09-17 23:00 於 09-18 00:15 已知；第一版預報 09-18 00:30 才入庫。
    # 最後一個起點須留 6 小時已有負載的目標時段。
    assert origin_runs(screening.eligible) == [
        (pd.Timestamp("2026-09-18 01:15"), pd.Timestamp("2026-09-20 17:15"))
    ]
    checks = {item.origin: item.check for item in screening.rejected}
    assert checks[pd.Timestamp("2026-09-18 00:15")] == "forecast storage"
    assert checks[pd.Timestamp("2026-09-09 00:15")] == "forecast storage"
    assert all(origin.minute == 15 for origin in screening.eligible)


def test_screening_trains_no_model(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    """Without observed weather no model can be trained, yet the standard checks never need it."""
    untrainable = replace(data, weather=data.weather.iloc[:0])
    with pytest.raises(ValueError):
        fit_task(fast_task, untrainable)

    screening = screen_origins(fast_task, untrainable, HORIZON_HOURS, runtime=runtime)

    assert screening == screen_origins(fast_task, data, HORIZON_HOURS, runtime=runtime)
    assert screening.eligible


def test_a_standard_origin_reads_its_prediction_inputs_once(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    load_store = MagicMock(wraps=runtime.hourly_actual_load)

    rolling_origin_backtest(
        fast_task,
        data,
        [ORIGIN_1],
        HORIZON_HOURS,
        runtime=replace(runtime, hourly_actual_load=load_store),
    )

    assert load_store.latest_observation.call_count == 1
    assert load_store.series.call_count == 1


def test_the_weather_known_mode_needs_no_forecast_and_records_no_forecast_mode(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    early = pd.Timestamp("2026-09-17 23:15")
    report = rolling_origin_backtest(
        fast_task,
        data,
        [early, ORIGIN_1],
        HORIZON_HOURS,
        runtime=runtime,
        mode=BacktestMode.WEATHER_KNOWN,
        min_history_hours=24 * 8,
    )

    assert report.backtest_mode is BacktestMode.WEATHER_KNOWN
    assert report.forecast_modes == {early: None, ORIGIN_1: None}


def test_reports_of_different_modes_are_not_comparable(fast_task: TaskDefinition) -> None:
    standard = _report(1.85, (ORIGIN_1,), require_training(fast_task).params)
    weather_known = replace(standard, backtest_mode=BacktestMode.WEATHER_KNOWN)

    with pytest.raises(ValueError, match="backtest modes"):
        weather_known.beats(standard)


def test_an_origin_below_min_history_is_rejected_unless_overridden(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    early = pd.Timestamp("2026-09-18 03:15")
    shorter = replace_training(
        fast_task,
        policies=require_training(fast_task).policies.model_copy(
            update={"min_training_hours": 24 * 10}
        ),
    )

    with pytest.raises(ValueError, match=early.isoformat()) as exc_info:
        rolling_origin_backtest(shorter, data, [early], HORIZON_HOURS, runtime=runtime)
    report = rolling_origin_backtest(
        shorter, data, [early], HORIZON_HOURS, runtime=runtime, min_history_hours=24 * 9
    )

    assert "min_history_hours" in str(exc_info.value)
    assert report.min_history_hours == 24 * 9
    assert report.min_history_overridden is True


@pytest.mark.parametrize("mode", list(BacktestMode))
def test_an_origin_with_a_stale_load_anchor_is_rejected_with_servings_reason(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData, mode: BacktestMode
) -> None:
    """At 12:15 the newest known hour is 11:00, one hour and a quarter behind."""
    strict = replace(fast_task, stale_anchor_max_lag_hours=1)

    with pytest.raises(OriginRejectedError) as rejection:
        rolling_origin_backtest(strict, data, [ORIGIN_1], HORIZON_HOURS, runtime=runtime, mode=mode)

    assert rejection.value.check == "load anchor"
    assert isinstance(rejection.value.__cause__, StaleLoadAnchorError)
    assert str(rejection.value) == (
        "Origin 2026-09-19T12:15:00 failed load anchor check: Stale load anchor: latest actual "
        "load at 2026-09-19T11:00:00 lags request time 2026-09-19T12:15:00 by more than 1 hours."
    )


@pytest.mark.parametrize("mode", list(BacktestMode))
def test_an_origin_without_any_known_load_is_rejected_with_servings_reason(
    fast_task: TaskDefinition,
    runtime: TaskRuntime,
    data: TrainingData,
    tmp_path: Path,
    mode: BacktestMode,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    ensure_timescale_hypertables(engine)
    without_load = replace(runtime, hourly_actual_load=HourlyActualLoadStore(engine))

    with pytest.raises(OriginRejectedError) as rejection:
        rolling_origin_backtest(
            fast_task, data, [ORIGIN_1], HORIZON_HOURS, runtime=without_load, mode=mode
        )

    assert rejection.value.check == "load anchor"
    assert isinstance(rejection.value.__cause__, MissingLoadHistoryError)
    assert str(rejection.value) == (
        "Origin 2026-09-19T12:15:00 failed load anchor check: No persisted nationwide load "
        "history at or before 2026-09-19T12:15:00."
    )


def test_a_gap_in_the_load_known_at_the_origin_fails_lookback_completeness(
    fast_task: TaskDefinition, tmp_path: Path, data: TrainingData
) -> None:
    missing = ORIGIN_2 - pd.Timedelta(hours=12, minutes=15)
    runtime = build_source(tmp_path / "gapped.db", missing_load_hour=missing)

    with pytest.raises(ValueError, match=ORIGIN_2.isoformat()) as exc_info:
        rolling_origin_backtest(fast_task, data, [ORIGIN_2], HORIZON_HOURS, runtime=runtime)

    assert "lookback load completeness" in str(exc_info.value)
    assert f"first missing: {missing.isoformat()}" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, InsufficientLoadHistoryError)


def test_a_missing_target_hour_fails_horizon_load_completeness(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    missing = ORIGIN_2.floor("h") + pd.Timedelta(hours=3)
    gapped = replace(data, load=data.load[data.load["datetime"] != missing])

    with pytest.raises(ValueError, match="horizon load completeness"):
        rolling_origin_backtest(fast_task, gapped, [ORIGIN_2], HORIZON_HOURS, runtime=runtime)


def test_the_weather_known_mode_rejects_observed_weather_gaps_beyond_the_alignment_tolerance(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    gap = {ORIGIN_2.floor("h") + pd.Timedelta(hours=step) for step in (1, 2, 3)}
    gapped = replace(data, weather=data.weather[~data.weather["datetime"].isin(gap)])

    with pytest.raises(ValueError, match="horizon weather completeness") as exc_info:
        rolling_origin_backtest(
            fast_task,
            gapped,
            [ORIGIN_2],
            HORIZON_HOURS,
            runtime=runtime,
            mode=BacktestMode.WEATHER_KNOWN,
        )

    assert isinstance(exc_info.value.__cause__, WeatherUnavailableError)


def test_rolling_origin_backtest_rejects_a_repeated_origin(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    """A repeated origin is weighted twice in every metric while its forecast is kept once."""
    with pytest.raises(ValueError, match=f"listed more than once.*{ORIGIN_1.isoformat()}"):
        rolling_origin_backtest(
            fast_task,
            data,
            [ORIGIN_1, ORIGIN_1.isoformat(), ORIGIN_2],
            HORIZON_HOURS,
            runtime=runtime,
        )


@pytest.mark.parametrize("horizon_hours", [0, -1])
def test_rolling_origin_backtest_rejects_a_horizon_shorter_than_one_hour(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData, horizon_hours: int
) -> None:
    with pytest.raises(ValueError, match="horizon_hours"):
        rolling_origin_backtest(fast_task, data, [ORIGIN_1], horizon_hours, runtime=runtime)


def test_rolling_origin_backtest_rejects_no_origins(
    fast_task: TaskDefinition, runtime: TaskRuntime, data: TrainingData
) -> None:
    with pytest.raises(ValueError, match="origins must not be empty"):
        rolling_origin_backtest(fast_task, data, [], HORIZON_HOURS, runtime=runtime)


def _report(
    overall_mape: float, origins: tuple[pd.Timestamp, ...], params: BaseModel
) -> BacktestReport:
    return BacktestReport(
        overall_mape=overall_mape,
        mape_by_horizon={1: overall_mape, 2: overall_mape},
        predictions={origin: (28_000.0, 28_100.0) for origin in origins},
        origins=origins,
        horizon_hours=2,
        min_history_hours=216,
        min_history_overridden=False,
        params=params,
        backtest_mode=BacktestMode.STANDARD,
        forecast_modes=dict.fromkeys(origins, ForecastMode.NORMAL),
    )


def test_backtest_report_lower_overall_mape_beats_baseline(fast_task: TaskDefinition) -> None:
    """Seam: on the same origins, horizon and mode, strictly lower overall MAPE wins."""
    better = _report(1.85, (ORIGIN_1, ORIGIN_2), require_training(fast_task).params)
    worse = _report(2.40, (ORIGIN_1, ORIGIN_2), require_training(fast_task).params)

    assert better.beats(worse) is True
    assert worse.beats(better) is False
    assert better.beats(better) is False


def test_backtest_report_refuses_comparison_across_different_origins(
    fast_task: TaskDefinition,
) -> None:
    candidate = _report(1.85, (ORIGIN_1, ORIGIN_2), require_training(fast_task).params)
    baseline = _report(2.40, (ORIGIN_1,), require_training(fast_task).params)

    with pytest.raises(ValueError, match="origins"):
        candidate.beats(baseline)


def test_verify_non_overlapping_target_windows_rejects_shared_target_hour() -> None:
    """An eval origin whose first target hour is a search origin's last target hour is rejected."""
    search_origins = (pd.Timestamp("2026-10-28 18:15:00"),)
    eval_origins = (pd.Timestamp("2026-10-29 17:15:00"),)

    with pytest.raises(ValueError, match="2026-10-29T18:00:00"):
        verify_non_overlapping_target_windows(search_origins, eval_origins, horizon_hours=24)


def test_verify_non_overlapping_target_windows_rejects_eval_origin_before_search_origins() -> None:
    search_origins = (pd.Timestamp("2026-10-28 18:15:00"),)
    eval_origins = (pd.Timestamp("2026-10-26 18:15:00"),)

    with pytest.raises(ValueError, match="strictly later"):
        verify_non_overlapping_target_windows(search_origins, eval_origins, horizon_hours=24)


def test_verify_non_overlapping_target_windows_accepts_later_disjoint_windows() -> None:
    search_origins = (pd.Timestamp("2026-10-27 18:15:00"), pd.Timestamp("2026-10-28 18:15:00"))
    eval_origins = (pd.Timestamp("2026-10-29 18:15:00"), pd.Timestamp("2026-10-29 22:15:00"))

    verify_non_overlapping_target_windows(search_origins, eval_origins, horizon_hours=24)


def test_origin_runs_group_consecutive_hours() -> None:
    origins = (
        pd.Timestamp("2026-10-01 00:15"),
        pd.Timestamp("2026-10-01 01:15"),
        pd.Timestamp("2026-10-01 05:15"),
    )

    assert origin_runs(origins) == [
        (pd.Timestamp("2026-10-01 00:15"), pd.Timestamp("2026-10-01 01:15")),
        (pd.Timestamp("2026-10-01 05:15"), pd.Timestamp("2026-10-01 05:15")),
    ]
    assert origin_runs(()) == []


def test_split_takes_the_last_calendar_days_for_evaluation_and_earlier_disjoint_search() -> None:
    eligible = tuple(pd.date_range("2026-10-01 00:15", "2026-10-12 23:15", freq="h"))

    split = split_search_and_eval_origins(
        eligible, horizon_hours=24, eval_calendar_days=7, hour_step=6
    )

    assert split.eval_origins[0] == pd.Timestamp("2026-10-06 00:15")
    assert split.eval_origins[-1] == pd.Timestamp("2026-10-12 18:15")
    assert split.eval_calendar_days == 7
    assert split.search_origins[0] == pd.Timestamp("2026-10-01 00:15")
    assert split.search_origins[-1] == pd.Timestamp("2026-10-05 00:15")
    assert all(origin.hour % 6 == 0 for origin in (*split.search_origins, *split.eval_origins))


def test_split_without_room_for_search_origins_is_rejected() -> None:
    eligible = tuple(pd.date_range("2026-10-01 00:15", "2026-10-05 23:15", freq="h"))

    with pytest.raises(ValueError, match="search origins"):
        split_search_and_eval_origins(eligible, horizon_hours=24, eval_calendar_days=7, hour_step=6)


@pytest.mark.parametrize("hour_step", [0, -6, 25])
def test_split_rejects_an_hour_step_outside_one_to_twenty_four(hour_step: int) -> None:
    eligible = tuple(pd.date_range("2026-10-01 00:15", "2026-10-12 23:15", freq="h"))

    with pytest.raises(ValueError, match="hour_step"):
        split_search_and_eval_origins(
            eligible, horizon_hours=24, eval_calendar_days=7, hour_step=hour_step
        )


@pytest.mark.parametrize("eval_calendar_days", [0, -1])
def test_split_rejects_fewer_than_one_evaluation_day(eval_calendar_days: int) -> None:
    """`dates[-0:]` is every date and `dates[--1:]` drops only the first, so neither failed."""
    eligible = tuple(pd.date_range("2026-10-01 00:15", "2026-10-12 23:15", freq="h"))

    with pytest.raises(ValueError, match="eval_calendar_days"):
        split_search_and_eval_origins(
            eligible, horizon_hours=24, eval_calendar_days=eval_calendar_days, hour_step=6
        )


def test_split_rejects_a_horizon_shorter_than_one_hour() -> None:
    eligible = tuple(pd.date_range("2026-10-01 00:15", "2026-10-12 23:15", freq="h"))

    with pytest.raises(ValueError, match="horizon_hours"):
        split_search_and_eval_origins(eligible, horizon_hours=0, eval_calendar_days=7, hour_step=6)


def test_split_of_no_eligible_origins_is_rejected() -> None:
    with pytest.raises(ValueError, match="no eligible origins"):
        split_search_and_eval_origins((), horizon_hours=24, eval_calendar_days=7, hour_step=6)


def test_training_row_count_grows_with_the_origin_and_drops_rows_without_weather(
    fast_task: TaskDefinition,
) -> None:
    load, weather = hourly_load_with_weather(HOURS, LAST_HOUR)
    origin = pd.Timestamp(load["datetime"].iloc[260])
    complete = TrainingData(load=load, weather=weather, validation_start=origin)
    gap = weather["datetime"].between(load["datetime"].iloc[230], load["datetime"].iloc[235])
    gapped = TrainingData(load=load, weather=weather[~gap], validation_start=origin)

    count = training_row_count(fast_task, complete, origin)

    assert training_row_count(fast_task, complete, origin + pd.Timedelta(hours=1)) == count + 1
    assert training_row_count(fast_task, gapped, origin) < count


def test_recursive_regression_params_rejects_params_of_another_task_type() -> None:
    class OtherParams(BaseModel):
        horizon: int = 1

    task = replace_training(deployed_task(DYNAMIC_HORIZON_FORECAST), params=OtherParams())

    with pytest.raises(ValueError, match="recursive_regression"):
        recursive_regression_params(task)
