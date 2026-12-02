"""Rolling-origin backtest (滾動起點回測) for lab research (docs/reference/lab.md §2).

Each origin is a simulated issue time T on the issued forecast's schedule. The load
anchor is the newest hour known at T (知悉時間, ADR-0018), lead times count from T,
and in the standard mode weather is resolved by the serving rules, so a backtest
number compares directly with the issued forecasts' track record.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import cached_property
from pathlib import Path

import pandas as pd
from pydantic import BaseModel
from shiro_mlops.core.constants import DATETIME_COL, HOURS_PER_DAY, LOAD_MW_COL, SUBJECT_COL
from shiro_mlops.core.datetime_utils import standardize_taiwan_datetime
from shiro_mlops.data.hourly_actual_load import ONE_HOUR, is_stale_load_anchor
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.features.transformers import merge_weather_features
from shiro_mlops.tasks.artifact import DeclaredModel, platform_artifact, training_cutoff
from shiro_mlops.tasks.definition import TaskDefinition, require_training
from shiro_mlops.tasks.output_contracts import LOAD_CURVE, ORIGIN_COL
from shiro_mlops.tasks.prediction_inputs import (
    InsufficientLoadHistoryError,
    TaskUnavailableError,
    admit_prediction_inputs,
)
from shiro_mlops.tasks.runner import PredictionOutcome, TaskRuntime, fit_task, predict_task
from shiro_mlops.tasks.types import get_task_type
from shiro_mlops.tasks.types.base import (
    InputRequirements,
    PredictionData,
    TrainingData,
    WeatherInput,
)
from shiro_mlops.tasks.types.recursive_regression import TASK_TYPE_NAME as RECURSIVE_REGRESSION
from shiro_mlops.tasks.types.recursive_regression import (
    RecursiveRegressionParams,
    training_features,
)

from lab.timestamps import normalize_taiwan_timestamp

PREDICTION_COL = f"predicted_{LOAD_MW_COL}"
# SYNC(src/shiro_mlops/pipelines/issued_forecast.py): issued_forecast_schedule 的 cron 為
# "15 * * * *"，起點即模擬的發布時刻，對齊同一個分鐘。
ISSUE_MINUTE = 15


class BacktestMode(StrEnum):
    """回測模式: how an origin's weather is read (docs/reference/lab.md §2)."""

    STANDARD = "standard"
    """Weather as serving resolves it at T: forecast versions, fallbacks and degradation."""

    WEATHER_KNOWN = "weather_known"
    """Observed weather on the target hours; a diagnostic only, never a study's result."""


@dataclass(frozen=True)
class BacktestReport:
    """Summary of a rolling-origin backtest across a fixed origin set and horizon.

    ``forecast_modes`` holds each origin's 預報運行狀態 in the standard mode and
    ``None`` in the weather-known mode, which reads no forecast.
    """

    overall_mape: float
    mape_by_horizon: dict[int, float]
    predictions: dict[pd.Timestamp, tuple[float, ...]]
    origins: tuple[pd.Timestamp, ...]
    horizon_hours: int
    min_history_hours: int
    min_history_overridden: bool
    params: BaseModel
    backtest_mode: BacktestMode
    forecast_modes: dict[pd.Timestamp, ForecastMode | None]

    def beats(self, baseline: BacktestReport) -> bool:
        """Return True when this report achieves strictly lower overall MAPE on the same origins, horizon and mode."""
        self._require_comparable(baseline)
        return self.overall_mape < baseline.overall_mape

    def _require_comparable(self, other: BacktestReport) -> None:
        if self.origins != other.origins:
            raise ValueError(
                "Cannot compare BacktestReport instances with different origins: "
                f"{self.origins} != {other.origins}."
            )
        if self.horizon_hours != other.horizon_hours:
            raise ValueError(
                "Cannot compare BacktestReport instances with different horizon_hours: "
                f"{self.horizon_hours} != {other.horizon_hours}."
            )
        if self.backtest_mode != other.backtest_mode:
            raise ValueError(
                "Cannot compare BacktestReport instances with different backtest modes: "
                f"{self.backtest_mode} != {other.backtest_mode}."
            )


def rolling_origin_backtest(
    task: TaskDefinition,
    data: TrainingData,
    origins: Sequence[datetime | pd.Timestamp | str],
    horizon_hours: int,
    *,
    runtime: TaskRuntime,
    mode: BacktestMode = BacktestMode.STANDARD,
    min_history_hours: int | None = None,
) -> BacktestReport:
    """Evaluate ``task`` with rolling-origin backtesting over ``origins`` and ``horizon_hours``.

    ``runtime`` is the freeze the origins read as known at T (``open_freeze``); ``data``
    is that freeze's ``load_training_data``, whose final values train and score.
    """
    normalized_origins = _validate_backtest_inputs(origins, horizon_hours)
    effective_min_history = _effective_min_history(task, min_history_hours)
    context = _build_context(task, data, runtime, mode, horizon_hours, effective_min_history)
    forecasts = _collect_origin_forecasts(context, normalized_origins)
    overall_mape, mape_by_horizon = _compute_horizon_mape(forecasts, horizon_hours)

    return BacktestReport(
        overall_mape=overall_mape,
        mape_by_horizon=mape_by_horizon,
        predictions={origin: forecast.predicted for origin, forecast in forecasts.items()},
        origins=normalized_origins,
        horizon_hours=horizon_hours,
        min_history_hours=effective_min_history,
        min_history_overridden=min_history_hours is not None,
        params=require_training(task).params,
        backtest_mode=mode,
        forecast_modes={origin: forecast.forecast_mode for origin, forecast in forecasts.items()},
    )


@dataclass(frozen=True)
class OriginSplit:
    """Search origins and the later, target-disjoint evaluation origins (docs/reference/lab.md §3)."""

    search_origins: tuple[pd.Timestamp, ...]
    eval_origins: tuple[pd.Timestamp, ...]

    @property
    def eval_calendar_days(self) -> int:
        """Distinct calendar dates covered by the evaluation origins."""
        return len({origin.date() for origin in self.eval_origins})


@dataclass(frozen=True)
class RejectedOrigin:
    """A candidate origin and the first origin check it failed (docs/reference/lab.md §2)."""

    origin: pd.Timestamp
    check: str
    reason: str


@dataclass(frozen=True)
class OriginScreening:
    """Every candidate origin a freeze offers, split by the origin checks."""

    eligible: tuple[pd.Timestamp, ...]
    rejected: tuple[RejectedOrigin, ...]


class OriginRejectedError(ValueError):
    """An origin failed one of the origin checks; ``check`` names which one."""

    def __init__(self, message: str, *, check: str) -> None:
        super().__init__(message)
        self.check = check


def eligible_origins(
    task: TaskDefinition,
    data: TrainingData,
    horizon_hours: int,
    *,
    runtime: TaskRuntime,
    mode: BacktestMode = BacktestMode.STANDARD,
    min_history_hours: int | None = None,
) -> tuple[pd.Timestamp, ...]:
    """Every origin that ``rolling_origin_backtest`` would accept for ``data``."""
    return screen_origins(
        task, data, horizon_hours, runtime=runtime, mode=mode, min_history_hours=min_history_hours
    ).eligible


def screen_origins(
    task: TaskDefinition,
    data: TrainingData,
    horizon_hours: int,
    *,
    runtime: TaskRuntime,
    mode: BacktestMode = BacktestMode.STANDARD,
    min_history_hours: int | None = None,
) -> OriginScreening:
    """Run the backtest's origin checks on every scheduled issue time in ``data``, without fitting.

    Candidates are the issue times from the first load hour to the last one whose target
    hours all have load. The checks include the serving reads and the prediction input
    gate, so a study sees how many origins its freeze offers, and why the rest fail.
    """
    if horizon_hours < 1:
        raise ValueError("horizon_hours must be >= 1.")
    context = _build_context(
        task, data, runtime, mode, horizon_hours, _effective_min_history(task, min_history_hours)
    )
    if context.load.empty:
        return OriginScreening(eligible=(), rejected=())
    first_hour = context.load[DATETIME_COL].iloc[0].floor("h")
    last_hour = context.load[DATETIME_COL].iloc[-1] - pd.Timedelta(hours=horizon_hours)
    candidates = pd.date_range(
        first_hour + pd.Timedelta(minutes=ISSUE_MINUTE),
        last_hour + pd.Timedelta(minutes=ISSUE_MINUTE),
        freq="h",
    )
    accepted: list[pd.Timestamp] = []
    rejected: list[RejectedOrigin] = []
    for origin in candidates:
        try:
            _check_origin(context, origin)
        except OriginRejectedError as error:
            rejected.append(RejectedOrigin(origin, error.check, str(error)))
            continue
        accepted.append(origin)
    return OriginScreening(eligible=tuple(accepted), rejected=tuple(rejected))


def origin_runs(
    origins: Sequence[pd.Timestamp],
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Group sorted hourly origins into ``(first, last)`` runs of consecutive hours."""
    runs: list[tuple[pd.Timestamp, pd.Timestamp]] = []
    for origin in origins:
        if runs and origin - runs[-1][1] == pd.Timedelta(hours=1):
            runs[-1] = (runs[-1][0], origin)
        else:
            runs.append((origin, origin))
    return runs


def split_search_and_eval_origins(
    eligible: Sequence[pd.Timestamp],
    *,
    horizon_hours: int,
    eval_calendar_days: int,
    hour_step: int,
) -> OriginSplit:
    """Split eligible origins into search origins and evaluation origins on the last calendar days.

    Only origins whose hour is a multiple of ``hour_step`` are used. Evaluation origins
    are those on the last ``eval_calendar_days`` dates; search origins are the earlier
    ones whose target window ends before the first evaluation target hour.
    """
    if not 1 <= hour_step <= HOURS_PER_DAY:
        raise ValueError(f"hour_step must be between 1 and {HOURS_PER_DAY}, got {hour_step}.")
    if eval_calendar_days < 1:
        # A slice of the last 0 days is every day, and of the last -1 days all but the first.
        raise ValueError(f"eval_calendar_days must be >= 1, got {eval_calendar_days}.")
    if horizon_hours < 1:
        raise ValueError(f"horizon_hours must be >= 1, got {horizon_hours}.")
    sampled = [origin for origin in eligible if origin.hour % hour_step == 0]
    dates = sorted({origin.date() for origin in sampled})
    eval_dates = set(dates[-eval_calendar_days:])
    eval_origins = tuple(origin for origin in sampled if origin.date() in eval_dates)
    if not eval_origins:
        raise ValueError(f"no eligible origins on hours that are multiples of {hour_step}")
    latest_search = eval_origins[0] - pd.Timedelta(hours=horizon_hours)
    search_origins = tuple(origin for origin in sampled if origin <= latest_search)
    if not search_origins:
        raise ValueError(
            f"no search origins at or before {latest_search.isoformat()}: the eligible origins "
            f"span {len(dates)} calendar day(s), all taken by {eval_calendar_days} evaluation day(s)"
        )
    split = OriginSplit(search_origins=search_origins, eval_origins=eval_origins)
    verify_non_overlapping_target_windows(split.search_origins, split.eval_origins, horizon_hours)
    return split


def recursive_regression_params(task: TaskDefinition) -> RecursiveRegressionParams:
    """The ``[training]`` params typed as recursive-regression params; other task types are rejected."""
    training = require_training(task)
    if not isinstance(training.params, RecursiveRegressionParams):
        raise ValueError(f"expected a {RECURSIVE_REGRESSION} task, not {training.task_type}")
    return training.params


def training_row_count(
    task: TaskDefinition, data: TrainingData, origin: datetime | pd.Timestamp | str
) -> int:
    """Rows a recursive-regression backtest trains on with history up to ``origin``.

    Weighted weather has no value in hours where any reference point is missing, and
    those rows are dropped, so this discloses each candidate's training-row loss.
    """
    params = recursive_regression_params(task)
    normalized = normalize_taiwan_timestamp(origin)
    load, weather = _prepare_backtest_frames(task, data)
    truncated = TrainingData(
        load=load[load[DATETIME_COL] <= normalized].reset_index(drop=True),
        weather=weather[weather[DATETIME_COL] <= normalized].reset_index(drop=True),
        validation_start=normalized + pd.Timedelta(hours=1),
    )
    return len(training_features(params, truncated))


def verify_non_overlapping_target_windows(
    search_origins: Sequence[pd.Timestamp],
    eval_origins: Sequence[pd.Timestamp],
    horizon_hours: int,
) -> None:
    """Reject eval origins that are not strictly later than, or share target hours with, search origins."""
    search_targets = {ts for origin in search_origins for ts in target_hours(origin, horizon_hours)}
    eval_targets = {ts for origin in eval_origins for ts in target_hours(origin, horizon_hours)}
    overlap = search_targets & eval_targets
    if overlap:
        raise ValueError(
            "Evaluation target window overlaps with search target window "
            f"(earliest shared hour: {min(overlap).isoformat()})."
        )
    if min(eval_origins) <= max(search_origins):
        raise ValueError("Evaluation origins must be strictly later than all search origins.")


def target_hours(origin: pd.Timestamp, horizon_hours: int) -> pd.DatetimeIndex:
    """The target hours at lead times ``1..horizon_hours`` from ``origin``.

    A partial hour counts as one lead hour, as in the forecast track record, so lead 1
    is the hour after the one holding ``origin``.
    """
    return pd.date_range(start=origin.floor("h") + ONE_HOUR, periods=horizon_hours, freq="h")


def _effective_min_history(task: TaskDefinition, min_history_hours: int | None) -> int:
    if min_history_hours is None:
        return require_training(task).policies.min_training_hours
    return min_history_hours


def _validate_backtest_inputs(
    origins: Sequence[datetime | pd.Timestamp | str],
    horizon_hours: int,
) -> tuple[pd.Timestamp, ...]:
    if not origins:
        raise ValueError("origins must not be empty.")
    if horizon_hours < 1:
        raise ValueError("horizon_hours must be >= 1.")
    normalized = tuple(normalize_taiwan_timestamp(origin) for origin in origins)
    off_schedule = [origin for origin in normalized if origin != _issue_time(origin)]
    if off_schedule:
        listed = ", ".join(origin.isoformat() for origin in off_schedule)
        raise ValueError(
            f"origins must be issue times, {ISSUE_MINUTE} minutes past an hour "
            f"(issued_forecast_schedule); got {listed}"
        )
    repeated = sorted({origin for origin in normalized if normalized.count(origin) > 1})
    if repeated:
        # A repeated origin would count twice in every metric while keeping one forecast.
        listed = ", ".join(origin.isoformat() for origin in repeated)
        raise ValueError(f"origins must be distinct; listed more than once: {listed}")
    return normalized


def _issue_time(origin: pd.Timestamp) -> pd.Timestamp:
    return origin.floor("h") + pd.Timedelta(minutes=ISSUE_MINUTE)


@dataclass(frozen=True)
class _BacktestContext:
    """Inputs shared by every origin within one backtest run."""

    task: TaskDefinition
    load: pd.DataFrame
    weather: pd.DataFrame
    runtime: TaskRuntime
    mode: BacktestMode
    horizon_hours: int
    min_history_hours: int
    requirements: InputRequirements
    data: TrainingData

    @property
    def weather_fields(self) -> list[str]:
        return list(require_training(self.task).weather.fields)

    @cached_property
    def inputs_only(self) -> DeclaredModel:
        """A stand-in that reads the inputs a fitted model of this task declares, without predicting.

        Serving reads what a model's declaration names, and the declaration depends only
        on the task's recipe, so one fit on the whole training data, validation hours
        included, declares it for every origin the checks run on.
        """
        everything = dataclasses.replace(
            self.data, validation_start=self.load[DATETIME_COL].max() + ONE_HOUR
        )
        model = fit_task(self.task, everything).model
        declared = platform_artifact(
            self.task, model, everything, as_of=training_cutoff(everything)
        )
        return DeclaredModel(_InputsOnly(), declared.declaration)

    @cached_property
    def first_forecast_known_at(self) -> pd.Timestamp | None:
        known_at = self.runtime.cwa_weather.first_forecast_known_at()
        return None if known_at is None else pd.Timestamp(known_at)

    def aligned_horizon_weather(self, horizon_times: pd.DatetimeIndex) -> pd.DataFrame:
        """Observed weather on the target hours, each matched within two hours backward.

        An hour's match depends on that hour alone, never on the origin asking for it, so
        the freeze's hours are aligned once rather than once per candidate origin.
        """
        hourly = self._hourly_weather
        if hourly.index.is_unique and horizon_times.isin(hourly.index).all():
            return hourly.loc[horizon_times].rename_axis(DATETIME_COL).reset_index()
        return self._align(pd.DataFrame({DATETIME_COL: horizon_times}))

    @cached_property
    def _hourly_weather(self) -> pd.DataFrame:
        """Every hour from the first load hour to the last one plus the horizon, aligned."""
        if self.load.empty:
            return pd.DataFrame(columns=self.weather_fields, index=pd.DatetimeIndex([]))
        first = self.load[DATETIME_COL].iloc[0].floor("h")
        last = self.load[DATETIME_COL].iloc[-1] + pd.Timedelta(hours=self.horizon_hours)
        grid = pd.DataFrame({DATETIME_COL: pd.date_range(first, last, freq="h")})
        return self._align(grid).set_index(DATETIME_COL)

    def _align(self, grid: pd.DataFrame) -> pd.DataFrame:
        aligned = merge_weather_features(grid, self.weather)
        return aligned[[DATETIME_COL, *self.weather_fields]].sort_values(
            DATETIME_COL, ignore_index=True
        )


def _build_context(
    task: TaskDefinition,
    data: TrainingData,
    runtime: TaskRuntime,
    mode: BacktestMode,
    horizon_hours: int,
    min_history_hours: int,
) -> _BacktestContext:
    training = require_training(task)
    requirements = get_task_type(training.task_type).requirements(training.params)
    if mode is BacktestMode.STANDARD and requirements.weather is not WeatherInput.FORECAST:
        raise ValueError(
            f"The standard backtest predicts from forecast weather; {training.task_type} "
            f"reads {requirements.weather.value} weather."
        )
    load, weather = _prepare_backtest_frames(task, data)
    return _BacktestContext(
        task=task,
        load=load,
        weather=weather,
        runtime=runtime,
        mode=mode,
        horizon_hours=horizon_hours,
        min_history_hours=min_history_hours,
        requirements=requirements,
        data=data,
    )


def _prepare_backtest_frames(
    task: TaskDefinition,
    data: TrainingData,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    load = data.load[[DATETIME_COL, SUBJECT_COL, LOAD_MW_COL]].copy()
    load[DATETIME_COL] = standardize_taiwan_datetime(load[DATETIME_COL])
    load = (
        load.dropna(subset=[LOAD_MW_COL])
        .drop_duplicates(subset=[DATETIME_COL], keep="last")
        .sort_values(DATETIME_COL, ignore_index=True)
    )

    weather_fields = list(require_training(task).weather.fields)
    weather = data.weather[[DATETIME_COL, *weather_fields]].copy()
    weather[DATETIME_COL] = standardize_taiwan_datetime(weather[DATETIME_COL])
    weather = weather.sort_values(DATETIME_COL, ignore_index=True)
    return load, weather


@dataclass(frozen=True)
class _OriginForecast:
    """One origin's forecast at lead times ``1..horizon_hours`` and the actual load it is scored on."""

    predicted: tuple[float, ...]
    actual: tuple[float, ...]
    forecast_mode: ForecastMode | None


def _collect_origin_forecasts(
    context: _BacktestContext,
    origins: tuple[pd.Timestamp, ...],
) -> dict[pd.Timestamp, _OriginForecast]:
    return {origin: _evaluate_single_origin(context, origin) for origin in origins}


def _evaluate_single_origin(context: _BacktestContext, origin: pd.Timestamp) -> _OriginForecast:
    admitted = _check_origin(context, origin)
    model = _fit_origin(context, origin, admitted)
    if admitted.prediction_data is None:
        predictions = _serve(context, model, origin, admitted.anchor, admitted.targets).predictions
    else:
        predictions = model.predict(admitted.prediction_data)
    at_targets = predictions.set_index(DATETIME_COL)[PREDICTION_COL].reindex(admitted.targets)
    return _OriginForecast(
        predicted=tuple(float(value) for value in at_targets),
        actual=tuple(float(value) for value in admitted.horizon_load[LOAD_MW_COL]),
        forecast_mode=admitted.forecast_mode,
    )


@dataclass(frozen=True)
class _AdmittedOrigin:
    """An origin that passed every check (docs/reference/lab.md §2).

    ``prediction_data`` is ``None`` in the standard mode, where ``predict_task`` reads the
    inputs itself; ``forecast_mode`` is ``None`` in the weather-known mode.
    """

    anchor: pd.Timestamp
    targets: pd.DatetimeIndex
    train_load: pd.DataFrame
    horizon_load: pd.DataFrame
    prediction_data: PredictionData | None
    forecast_mode: ForecastMode | None


def _check_origin(context: _BacktestContext, origin: pd.Timestamp) -> _AdmittedOrigin:
    """Apply the origin checks (docs/reference/lab.md §2); raise ``OriginRejectedError`` naming the first failure."""
    if context.mode is BacktestMode.STANDARD:
        _require_forecasts_stored(context, origin)
    anchor = _known_load_anchor(context, origin)
    train_load = _slice_and_validate_origin_history(
        load=context.load,
        origin=origin,
        anchor=anchor,
        min_history_hours=context.min_history_hours,
    )
    targets = target_hours(origin, context.horizon_hours)
    prediction_data: PredictionData | None = None
    forecast_mode: ForecastMode | None = None
    if context.mode is BacktestMode.STANDARD:
        forecast_mode = _serve(context, context.inputs_only, origin, anchor, targets).mode
    else:
        prediction_data = _admit_weather_known_inputs(context, origin, anchor, targets)
    horizon_load = _slice_and_validate_horizon_load(
        load=context.load, origin=origin, horizon_times=targets
    )
    return _AdmittedOrigin(
        anchor=anchor,
        targets=targets,
        train_load=train_load,
        horizon_load=horizon_load,
        prediction_data=prediction_data,
        forecast_mode=forecast_mode,
    )


class _InputsOnly:
    """Stands in for a fitted model so the checks run serving's reads and gate without fitting."""

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return pd.DataFrame({DATETIME_COL: pd.DatetimeIndex([]), PREDICTION_COL: []})

    def save(self, directory: Path) -> None:
        raise NotImplementedError("a stand-in for the origin checks is never saved")


def _require_forecasts_stored(context: _BacktestContext, origin: pd.Timestamp) -> None:
    known_at = context.first_forecast_known_at
    if known_at is None or origin < known_at:
        first = (
            "none is stored" if known_at is None else f"the first was stored {known_at.isoformat()}"
        )
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed forecast storage check: the standard backtest "
            f"needs a CWA forecast version known at the origin; {first}.",
            check="forecast storage",
        )


def _known_load_anchor(context: _BacktestContext, origin: pd.Timestamp) -> pd.Timestamp:
    """The newest load hour known at ``origin``; like serving, a stale or missing one refuses."""
    latest = context.runtime.hourly_actual_load.latest_observation(
        origin.to_pydatetime(), known_by=origin.to_pydatetime(), subject=context.task.subject
    )
    if latest is None:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed load anchor check: no load hour known at the origin.",
            check="load anchor",
        )
    anchor = pd.Timestamp(latest.hour)
    max_lag_hours = context.task.stale_anchor_max_lag_hours
    if is_stale_load_anchor(anchor, origin, max_lag_hours):
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed load anchor check: the newest load hour known "
            f"at the origin, {anchor.isoformat()}, lags it by more than {max_lag_hours} hours.",
            check="load anchor",
        )
    return anchor


def _slice_and_validate_origin_history(
    *,
    load: pd.DataFrame,
    origin: pd.Timestamp,
    anchor: pd.Timestamp,
    min_history_hours: int,
) -> pd.DataFrame:
    train_load = load[load[DATETIME_COL] <= anchor].reset_index(drop=True)
    accumulated_hours = int(train_load[DATETIME_COL].nunique())
    if accumulated_hours < min_history_hours:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed minimum history check: "
            f"{accumulated_hours} valid load hours <= load anchor {anchor.isoformat()}, "
            f"requires min_history_hours={min_history_hours}.",
            check="minimum history",
        )
    return train_load


def _slice_and_validate_horizon_load(
    *,
    load: pd.DataFrame,
    origin: pd.Timestamp,
    horizon_times: pd.DatetimeIndex,
) -> pd.DataFrame:
    horizon_load = load[load[DATETIME_COL].isin(horizon_times)].sort_values(
        DATETIME_COL, ignore_index=True
    )
    missing_horizon_load = horizon_times.difference(pd.DatetimeIndex(horizon_load[DATETIME_COL]))
    if len(missing_horizon_load) > 0:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed horizon load completeness check: "
            f"missing {len(missing_horizon_load)} hour(s) in target horizon "
            f"(first missing: {missing_horizon_load[0].isoformat()}).",
            check="horizon load completeness",
        )
    return horizon_load


def _serve(
    context: _BacktestContext,
    model: DeclaredModel,
    origin: pd.Timestamp,
    anchor: pd.Timestamp,
    targets: pd.DatetimeIndex,
) -> PredictionOutcome:
    """``predict_task`` at the origin, through the last target hour; refusals become origin checks."""
    try:
        return predict_task(
            context.task,
            model,
            context.runtime,
            as_of=origin.to_pydatetime(),
            horizon_hours=_served_hours(anchor, targets),
        )
    except TaskUnavailableError as error:
        raise _input_rejection(origin, error) from error


def _served_hours(anchor: pd.Timestamp, targets: pd.DatetimeIndex) -> int:
    """Hours from the anchor through the last target hour: serving predicts from the anchor."""
    return int((targets[-1] - anchor) // pd.Timedelta(hours=1))


def _admit_weather_known_inputs(
    context: _BacktestContext,
    origin: pd.Timestamp,
    anchor: pd.Timestamp,
    targets: pd.DatetimeIndex,
) -> PredictionData:
    """Serving's load history known at the origin, with observed weather on the target hours."""
    history = context.runtime.hourly_actual_load.series(
        start=(anchor - pd.Timedelta(hours=context.requirements.lookback_hours)).to_pydatetime(),
        end=(anchor + ONE_HOUR).to_pydatetime(),
        known_by=origin.to_pydatetime(),
        subject=context.task.subject,
    ).assign(**{SUBJECT_COL: context.task.subject})
    weather_hours = pd.date_range(anchor + ONE_HOUR, targets[-1], freq="h")
    try:
        return admit_prediction_inputs(
            context.requirements,
            anchor=anchor,
            load=history,
            weather=context.aligned_horizon_weather(weather_hours),
            weather_fields=context.weather_fields,
            horizon_hours=_served_hours(anchor, targets),
            subject=context.task.subject,
        )
    except TaskUnavailableError as error:
        raise _input_rejection(origin, error) from error


def _input_rejection(origin: pd.Timestamp, error: TaskUnavailableError) -> OriginRejectedError:
    if isinstance(error, InsufficientLoadHistoryError):
        first_missing = "NaT" if error.first_missing is None else error.first_missing.isoformat()
        return OriginRejectedError(
            f"Origin {origin.isoformat()} failed lookback load completeness check "
            f"(prediction input gate): {error} (first missing: {first_missing})",
            check="lookback load completeness",
        )
    return OriginRejectedError(
        f"Origin {origin.isoformat()} failed horizon weather completeness check "
        f"(prediction input gate): {error}",
        check="horizon weather completeness",
    )


def _fit_origin(
    context: _BacktestContext, origin: pd.Timestamp, admitted: _AdmittedOrigin
) -> DeclaredModel:
    """Train on load and observed weather through the anchor; targets keep their final values.

    The model is declared as platform training at the origin would declare it, so serving
    reads the inputs its recipe names.
    """
    anchor = admitted.anchor
    train_weather = context.weather[context.weather[DATETIME_COL] <= anchor].reset_index(drop=True)
    truncated_data = TrainingData(
        load=admitted.train_load,
        weather=train_weather,
        validation_start=anchor + ONE_HOUR,
    )
    model = fit_task(context.task, truncated_data).model
    return platform_artifact(context.task, model, truncated_data, as_of=origin.to_pydatetime())


def _compute_horizon_mape(
    forecasts: dict[pd.Timestamp, _OriginForecast],
    horizon_hours: int,
) -> tuple[float, dict[int, float]]:
    """Score with the load curve contract's scorer, the one the evaluation gate uses.

    Every origin forecasts every lead hour, so the scorer's equal-weight mean of the
    per-lead MAPEs is the backtest's overall MAPE.
    """
    predictions = pd.concat(
        [
            pd.DataFrame(
                {
                    ORIGIN_COL: origin.floor("h"),
                    DATETIME_COL: target_hours(origin, horizon_hours),
                    PREDICTION_COL: forecast.predicted,
                    LOAD_MW_COL: forecast.actual,
                }
            )
            for origin, forecast in forecasts.items()
        ],
        ignore_index=True,
    )
    actual = predictions[[DATETIME_COL, LOAD_MW_COL]].drop_duplicates(DATETIME_COL)
    score = LOAD_CURVE.score(predictions.drop(columns=LOAD_MW_COL), actual)
    if score.core_metric is None:
        raise ValueError("No origin forecast holds a scorable lead hour")
    mape_by_horizon = {
        step: float(score.metrics[f"mape_lead_{step}"]) for step in range(1, horizon_hours + 1)
    }
    return float(score.core_metric), mape_by_horizon
