"""Rolling-origin backtest (滾動起點回測) for lab research."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property

import numpy as np
import pandas as pd
from pydantic import BaseModel
from shiro_mlops.core.constants import DATETIME_COL, HOURS_PER_DAY, LOAD_MW_COL, SUBJECT_COL
from shiro_mlops.core.datetime_utils import standardize_taiwan_datetime
from shiro_mlops.features.transformers import merge_weather_features
from shiro_mlops.models.evaluator import evaluate_forecast
from shiro_mlops.tasks.definition import TaskDefinition, require_training
from shiro_mlops.tasks.prediction_inputs import (
    InsufficientLoadHistoryError,
    TaskUnavailableError,
    admit_prediction_inputs,
)
from shiro_mlops.tasks.runner import fit_task
from shiro_mlops.tasks.types import get_task_type
from shiro_mlops.tasks.types.base import InputRequirements, PredictionData, TrainingData
from shiro_mlops.tasks.types.recursive_regression import TASK_TYPE_NAME as RECURSIVE_REGRESSION
from shiro_mlops.tasks.types.recursive_regression import (
    RecursiveRegressionParams,
    training_features,
)

from lab.timestamps import normalize_taiwan_timestamp

PREDICTION_COL = f"predicted_{LOAD_MW_COL}"


@dataclass(frozen=True)
class BacktestReport:
    """Summary of a rolling-origin backtest across a fixed origin set and horizon."""

    overall_mape: float
    mape_by_horizon: dict[int, float]
    predictions: dict[pd.Timestamp, tuple[float, ...]]
    origins: tuple[pd.Timestamp, ...]
    horizon_hours: int
    min_history_hours: int
    min_history_overridden: bool
    params: BaseModel

    def beats(self, baseline: BacktestReport) -> bool:
        """Return True when this report achieves strictly lower overall MAPE on the same origins and horizon."""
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


def rolling_origin_backtest(
    task: TaskDefinition,
    data: TrainingData,
    origins: Sequence[datetime | pd.Timestamp | str],
    horizon_hours: int,
    *,
    min_history_hours: int | None = None,
) -> BacktestReport:
    """Evaluate ``task`` with rolling-origin backtesting over ``origins`` and ``horizon_hours``."""
    normalized_origins = _validate_backtest_inputs(origins, horizon_hours)
    effective_min_history = (
        require_training(task).policies.min_training_hours
        if min_history_hours is None
        else min_history_hours
    )
    context = _build_context(task, data, horizon_hours, effective_min_history)
    predictions, y_true_by_step, y_pred_by_step = _collect_origin_forecasts(
        context, normalized_origins
    )
    overall_mape, mape_by_horizon = _compute_horizon_mape(
        y_true_by_step, y_pred_by_step, horizon_hours
    )

    return BacktestReport(
        overall_mape=overall_mape,
        mape_by_horizon=mape_by_horizon,
        predictions=predictions,
        origins=normalized_origins,
        horizon_hours=horizon_hours,
        min_history_hours=effective_min_history,
        min_history_overridden=min_history_hours is not None,
        params=require_training(task).params,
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
    """Every hourly candidate origin in a snapshot, split by the origin checks."""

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
    min_history_hours: int | None = None,
) -> tuple[pd.Timestamp, ...]:
    """Every hourly origin that ``rolling_origin_backtest`` would accept for ``data``."""
    return screen_origins(task, data, horizon_hours, min_history_hours=min_history_hours).eligible


def screen_origins(
    task: TaskDefinition,
    data: TrainingData,
    horizon_hours: int,
    *,
    min_history_hours: int | None = None,
) -> OriginScreening:
    """Run the backtest's origin checks on every hourly candidate in ``data``, without fitting.

    The checks include the prediction input gate, so a study can see how many origins its
    snapshot offers, and why the rest fail, before choosing any.
    """
    if horizon_hours < 1:
        raise ValueError("horizon_hours must be >= 1.")
    effective_min_history = (
        require_training(task).policies.min_training_hours
        if min_history_hours is None
        else min_history_hours
    )
    context = _build_context(task, data, horizon_hours, effective_min_history)
    if context.load.empty:
        return OriginScreening(eligible=(), rejected=())
    candidates = pd.date_range(
        context.load[DATETIME_COL].iloc[0],
        context.load[DATETIME_COL].iloc[-1] - pd.Timedelta(hours=horizon_hours),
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
    """Rows a recursive-regression backtest trains on at ``origin``.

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
    """Return the forecast target hours ``origin + 1h .. origin + horizon_hours``."""
    return pd.date_range(start=origin + pd.Timedelta(hours=1), periods=horizon_hours, freq="h")


def _validate_backtest_inputs(
    origins: Sequence[datetime | pd.Timestamp | str],
    horizon_hours: int,
) -> tuple[pd.Timestamp, ...]:
    if not origins:
        raise ValueError("origins must not be empty.")
    if horizon_hours < 1:
        raise ValueError("horizon_hours must be >= 1.")
    normalized = tuple(normalize_taiwan_timestamp(origin) for origin in origins)
    repeated = sorted({origin for origin in normalized if normalized.count(origin) > 1})
    if repeated:
        # A repeated origin would count twice in every metric while keeping one forecast.
        listed = ", ".join(origin.isoformat() for origin in repeated)
        raise ValueError(f"origins must be distinct; listed more than once: {listed}")
    return normalized


@dataclass(frozen=True)
class _BacktestContext:
    """Inputs shared by every origin within one backtest run."""

    task: TaskDefinition
    load: pd.DataFrame
    weather: pd.DataFrame
    horizon_hours: int
    min_history_hours: int
    requirements: InputRequirements

    @property
    def weather_fields(self) -> list[str]:
        return list(require_training(self.task).weather.fields)

    def aligned_horizon_weather(self, horizon_times: pd.DatetimeIndex) -> pd.DataFrame:
        """Observed weather on the target hours, each matched within two hours backward.

        An hour's match depends on that hour alone, never on the origin asking for it, so
        the snapshot's hours are aligned once; ``eligible_origins`` used to realign the
        horizon for every candidate origin, about half of its run time.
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
    horizon_hours: int,
    min_history_hours: int,
) -> _BacktestContext:
    training = require_training(task)
    load, weather = _prepare_backtest_frames(task, data)
    return _BacktestContext(
        task=task,
        load=load,
        weather=weather,
        horizon_hours=horizon_hours,
        min_history_hours=min_history_hours,
        requirements=get_task_type(training.task_type).requirements(training.params),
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


def _collect_origin_forecasts(
    context: _BacktestContext,
    origins: tuple[pd.Timestamp, ...],
) -> tuple[dict[pd.Timestamp, tuple[float, ...]], dict[int, list[float]], dict[int, list[float]]]:
    steps = range(1, context.horizon_hours + 1)
    y_true_by_step: dict[int, list[float]] = {step: [] for step in steps}
    y_pred_by_step: dict[int, list[float]] = {step: [] for step in steps}
    predictions: dict[pd.Timestamp, tuple[float, ...]] = {}

    for origin in origins:
        horizon_load, forecast = _evaluate_single_origin(context, origin)
        predictions[origin] = tuple(float(value) for value in forecast[PREDICTION_COL])
        for step_idx, step in enumerate(steps):
            y_true_by_step[step].append(float(horizon_load[LOAD_MW_COL].iloc[step_idx]))
            y_pred_by_step[step].append(predictions[origin][step_idx])

    return predictions, y_true_by_step, y_pred_by_step


def _evaluate_single_origin(
    context: _BacktestContext,
    origin: pd.Timestamp,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    admitted = _check_origin(context, origin)
    forecast = _fit_and_predict_origin(context, origin, admitted)
    return admitted.horizon_load, forecast


@dataclass(frozen=True)
class _AdmittedOrigin:
    """An origin that passed every check (docs/reference/lab.md §2)."""

    train_load: pd.DataFrame
    horizon_load: pd.DataFrame
    prediction_data: PredictionData


def _check_origin(context: _BacktestContext, origin: pd.Timestamp) -> _AdmittedOrigin:
    """Apply the origin checks (docs/reference/lab.md §2); raise ``ValueError`` naming the first failure."""
    train_load = _slice_and_validate_origin_history(
        load=context.load,
        origin=origin,
        min_history_hours=context.min_history_hours,
    )
    horizon_times = target_hours(origin, context.horizon_hours)
    prediction_data = _admit_origin_inputs(context, origin, train_load, horizon_times)
    horizon_load = _slice_and_validate_horizon_load(
        load=context.load,
        origin=origin,
        horizon_times=horizon_times,
    )
    return _AdmittedOrigin(train_load, horizon_load, prediction_data)


def _slice_and_validate_origin_history(
    *,
    load: pd.DataFrame,
    origin: pd.Timestamp,
    min_history_hours: int,
) -> pd.DataFrame:
    train_load = load[load[DATETIME_COL] <= origin].reset_index(drop=True)
    accumulated_hours = int(train_load[DATETIME_COL].nunique())
    if accumulated_hours < min_history_hours:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed minimum history check: "
            f"{accumulated_hours} valid load hours <= origin, "
            f"requires min_history_hours={min_history_hours}.",
            check="minimum history",
        )
    return train_load


def _admit_origin_inputs(
    context: _BacktestContext,
    origin: pd.Timestamp,
    train_load: pd.DataFrame,
    horizon_times: pd.DatetimeIndex,
) -> PredictionData:
    """Hand the origin's load and aligned observed weather to the gate serving uses."""
    try:
        return admit_prediction_inputs(
            context.requirements,
            anchor=origin,
            load=train_load,
            weather=context.aligned_horizon_weather(horizon_times),
            weather_fields=context.weather_fields,
            horizon_hours=context.horizon_hours,
            subject=context.task.subject,
        )
    except InsufficientLoadHistoryError as error:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed lookback load completeness check "
            f"(prediction input gate): {error} "
            f"(first missing: {'NaT' if error.first_missing is None else error.first_missing.isoformat()})",
            check="lookback load completeness",
        ) from error
    except TaskUnavailableError as error:
        raise OriginRejectedError(
            f"Origin {origin.isoformat()} failed horizon weather completeness check "
            f"(prediction input gate): {error}",
            check="horizon weather completeness",
        ) from error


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


def _fit_and_predict_origin(
    context: _BacktestContext,
    origin: pd.Timestamp,
    admitted: _AdmittedOrigin,
) -> pd.DataFrame:
    train_weather = context.weather[context.weather[DATETIME_COL] <= origin].reset_index(drop=True)
    truncated_data = TrainingData(
        load=admitted.train_load,
        weather=train_weather,
        validation_start=origin + pd.Timedelta(hours=1),
    )
    trained = fit_task(context.task, truncated_data)
    return trained.model.predict(admitted.prediction_data).sort_values(
        DATETIME_COL, ignore_index=True
    )


def _compute_horizon_mape(
    y_true_by_step: dict[int, list[float]],
    y_pred_by_step: dict[int, list[float]],
    horizon_hours: int,
) -> tuple[float, dict[int, float]]:
    all_y_true = np.array(
        [val for step in range(1, horizon_hours + 1) for val in y_true_by_step[step]],
        dtype=float,
    )
    all_y_pred = np.array(
        [val for step in range(1, horizon_hours + 1) for val in y_pred_by_step[step]],
        dtype=float,
    )
    overall_mape = float(evaluate_forecast(all_y_true, all_y_pred)["mape"])
    mape_by_horizon = {
        step: float(
            evaluate_forecast(
                np.array(y_true_by_step[step], dtype=float),
                np.array(y_pred_by_step[step], dtype=float),
            )["mape"]
        )
        for step in range(1, horizon_hours + 1)
    }
    return overall_mape, mape_by_horizon
