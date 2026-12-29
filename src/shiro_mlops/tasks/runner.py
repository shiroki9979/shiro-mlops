"""Task runner: the single entry point Dagster and the API use to train, monitor, and serve tasks.

The runner owns I/O and the shared components (ADR-0009): the minimum
accumulation gate, bounded data retrieval, the stale load anchor rule, and
weather resolution with degradation; the forecast mode is never set here but
derived from the weather sources (``src/shiro_mlops/data/weather_resolution.py``).
The prediction input gate (``src/shiro_mlops/tasks/prediction_inputs.py``) judges
the frames it reads before any task type sees them; task types only ever receive
in-memory frames. Every time-dependent decision takes an explicit ``as_of`` in
Taiwan-local naive time. Serving reads its prediction inputs as known at ``as_of``
(``known_by=as_of``, 知悉時間, ADR-0018); training reads final values (``known_by=None``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pandas as pd

from shiro_mlops.core.constants import (
    DATETIME_COL,
    LOAD_MW_COL,
    MAX_HORIZON_HOURS,
    SUBJECT_COL,
)
from shiro_mlops.core.datetime_utils import with_datetime_column
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load import ONE_HOUR, floor_to_hour, is_stale_load_anchor
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore, HourlyLoadObservation
from shiro_mlops.data.weather_resolution import (
    ForecastMode,
    WeatherCoverageError,
    WeatherValueSource,
    resolve_weather,
)
from shiro_mlops.tasks.accumulation import TrainingLoadReadiness, check_training_load_readiness
from shiro_mlops.tasks.artifact import DeclaredModel, ServingInputs, serving_inputs
from shiro_mlops.tasks.definition import TaskDefinition, WeatherSpec, require_training

# WHY-NOT(InsufficientLoadHistoryError): 看似未用的匯入是重新匯出；例外定義於預測輸入關卡，
# runner 本身不引用它；只有 runner 的兩支整合測試由此匯入，保留這條既有匯入路徑。
from shiro_mlops.tasks.prediction_inputs import (
    InsufficientLoadHistoryError as InsufficientLoadHistoryError,
)
from shiro_mlops.tasks.prediction_inputs import (
    TaskUnavailableError,
    WeatherUnavailableError,
    admit_prediction_inputs,
    require_load_coverage,
)
from shiro_mlops.tasks.types import get_task_type
from shiro_mlops.tasks.types.base import (
    PredictionData,
    TaskModel,
    Trained,
    TrainingData,
    WeatherInput,
)
from shiro_mlops.tasks.weighted_weather import (
    HourInputs,
    PointInput,
    PointResolution,
    PointWeather,
    WeightedWeather,
    point_values_at,
    weighted_observations,
    weighted_resolution,
)

if TYPE_CHECKING:
    from shiro_mlops.data.repository import TimeSeriesRepository

TARGET_COLUMNS = [DATETIME_COL, SUBJECT_COL, LOAD_MW_COL]
VALIDATION_WINDOW = timedelta(days=14)
"""Platform training validates on, and the evaluation gate scores, this many days (ADR-0020 §2.3)."""


@dataclass(frozen=True)
class TaskRuntime:
    """The only stores the runner reads task data through.

    ``hourly_actual_load`` holds the hourly actual load every task targets;
    ``cwa_weather`` holds the CWA observations and forecasts every task reads weather from.
    """

    hourly_actual_load: HourlyActualLoadStore
    cwa_weather: CWAWeatherStore

    @classmethod
    def from_composition_root(cls, root: TimeSeriesRepository) -> TaskRuntime:
        """Take the two task stores out of the composition root; the runtime keeps no reference to it."""
        return cls(
            hourly_actual_load=root.hourly_actual_load_store, cwa_weather=root.cwa_weather_store
        )


class TaskNotReady(RuntimeError):  # noqa: N818 - name fixed by the #66 interface design
    """Persisted target history does not yet allow training (minimum accumulation unmet)."""

    def __init__(self, readiness: TrainingLoadReadiness):
        super().__init__(readiness.reason)
        self.readiness = readiness


class MissingLoadHistoryError(TaskUnavailableError):
    """No persisted target history exists to anchor a prediction."""


class StaleLoadAnchorError(TaskUnavailableError):
    """The latest actual load is too old to anchor a recursive forecast."""


class ObservedInputsIncompleteError(TaskUnavailableError):
    """Gaps in observed load or weather leave no requested hour that can be scored."""


@dataclass(frozen=True)
class Ready:
    """The task can serve a full-horizon prediction now, in this forecast mode."""

    mode: ForecastMode


@dataclass(frozen=True)
class InputsUnavailable:
    """The inputs cannot support a prediction now; like 無法產出 (GLOSSARY), not a forecast mode."""

    reason: str


@dataclass(frozen=True)
class PredictionOutcome:
    """A task prediction with its load anchor, the weighted weather it used and that weather's inputs.

    ``inputs`` holds, per prediction row, each weather field's value and source at
    every reference point.
    """

    subject: str
    load_anchor: pd.Timestamp
    mode: ForecastMode
    predictions: pd.DataFrame
    weather: pd.DataFrame
    inputs: tuple[HourInputs, ...]


# --- Training ------------------------------------------------------------------------------


def check_training_readiness(
    task: TaskDefinition, runtime: TaskRuntime, *, as_of: datetime | None = None
) -> TrainingLoadReadiness:
    """Summarize target history through ``as_of`` against the minimum accumulation."""
    return check_training_load_readiness(
        runtime.hourly_actual_load,
        require_training(task).policies.min_training_hours,
        subject=task.subject,
        as_of=as_of,
    )


def load_training_data(
    task: TaskDefinition, runtime: TaskRuntime, *, as_of: datetime
) -> TrainingData:
    """Gate on accumulation, then read target history and observed weather up to ``as_of``.

    The gate counts all accumulated history; the read keeps only the training window
    (``training.policies.max_training_hours``) when the task declares one. Observed weather and
    the validation split (the last ``VALIDATION_WINDOW``) follow the target rows that were read. Every row counts, however
    late it was written, so targets take their final values.
    """
    policies = require_training(task).policies
    readiness = check_training_readiness(task, runtime, as_of=as_of)
    if not readiness.ready:
        raise TaskNotReady(readiness)
    load = _fetch_target(
        task,
        runtime.hourly_actual_load,
        start=_training_window_start(policies.max_training_hours, as_of),
        through=as_of,
        known_by=None,
    )
    if load.empty:
        raise ValueError(f"No {task.subject} target rows at or before {as_of.isoformat()}")
    first, last = load[DATETIME_COL].min(), load[DATETIME_COL].max()
    return TrainingData(
        load=load,
        weather=load_observed_weather(task, runtime, start=first, end=last, known_by=None),
        validation_start=_validation_start(load[DATETIME_COL]),
    )


def train_task(task: TaskDefinition, runtime: TaskRuntime, *, as_of: datetime) -> Trained:
    """Train the task's type on data known at ``as_of``; raises ``TaskNotReady`` first."""
    return fit_task(task, load_training_data(task, runtime, as_of=as_of))


def fit_task(task: TaskDefinition, data: TrainingData) -> Trained:
    """Train the task's type on training data that was already read and gated."""
    training = require_training(task)
    return get_task_type(training.task_type).train(training.params, data)


def training_table(data: TrainingData) -> pd.DataFrame:
    """Serialize target and observed weather across the union of their hourly timelines."""
    return data.load.merge(data.weather, on=DATETIME_COL, how="outer").sort_values(
        DATETIME_COL, ignore_index=True
    )


def training_data_from_table(task: TaskDefinition, table: pd.DataFrame) -> TrainingData:
    """Invert ``training_table``: restore target rows with load and weather rows with observations.

    ``validation_start`` is recomputed from the restored target hours with the same
    shared split, matching the value ``load_training_data`` derived.
    """
    fields = list(require_training(task).weather.fields)
    load = (
        table[TARGET_COLUMNS]
        .dropna(subset=[LOAD_MW_COL])
        .sort_values(DATETIME_COL, ignore_index=True)
    )
    weather = (
        table[[DATETIME_COL, *fields]]
        .dropna(subset=fields, how="all")
        .sort_values(DATETIME_COL, ignore_index=True)
    )
    return TrainingData(
        load=load,
        weather=weather,
        validation_start=_validation_start(load[DATETIME_COL]),
    )


def load_observed_weather(
    task: TaskDefinition,
    runtime: TaskRuntime,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    known_by: datetime | None,
) -> pd.DataFrame:
    """Observed weighted weather over the task's reference points, limited to its weather fields.

    An hour that any reference point did not observe has no weighted value (ADR-0012).
    Only observations written by ``known_by`` count; ``None`` counts every observation.
    """
    weather = require_training(task).weather
    points = _observed_points(weather, runtime, start=start, end=end, known_by=known_by)
    return weighted_observations(points, weather.fields)


def _observed_points(
    weather: WeatherSpec,
    runtime: TaskRuntime,
    *,
    start: datetime | None,
    end: datetime | None,
    known_by: datetime | None,
) -> list[PointWeather]:
    """Each reference point's own observations of the weather fields written by ``known_by``."""
    points = []
    for point in weather.reference_points:
        observed = runtime.cwa_weather.fetch_weather_range(
            reference_point=point.location, start_time=start, end_time=end, known_by=known_by
        )
        observed = with_datetime_column(observed)[[DATETIME_COL, *weather.fields]]
        points.append(PointWeather(point.location.alias, point.weight, observed))
    return points


# --- Serving -------------------------------------------------------------------------------


def check_task_ready(
    task: TaskDefinition, model: DeclaredModel, runtime: TaskRuntime, *, as_of: datetime
) -> Ready | InputsUnavailable:
    """Whether a fresh load anchor and full-horizon weather are available to the model."""
    inputs = serving_inputs(model)
    weather_path = _weather_path(inputs)
    try:
        prepared = ServingAnchor.resolve(task, runtime, as_of=as_of).prepare(
            inputs, horizon_hours=weather_path.readiness_horizon_hours
        )
        weather = weather_path.probe(model, prepared.data, prepared.weather)
    except TaskUnavailableError as error:
        return InputsUnavailable(str(error))
    return Ready(weather.mode)


def predict_task(
    task: TaskDefinition,
    model: DeclaredModel,
    runtime: TaskRuntime,
    *,
    as_of: datetime,
    horizon_hours: int | None,
) -> PredictionOutcome:
    """Predict from persisted data as known at ``as_of``, reading the inputs the model declares.

    The declaration alone decides lookback, weather mode and weighted weather (ADR-0019 §2.5).

    ``ServingAnchor.prepare`` says what ``horizon_hours`` means. Each outcome weather row
    and source belongs to the prediction row at the same position. Raises ``MissingLoadHistoryError``,
    ``StaleLoadAnchorError``, ``InsufficientLoadHistoryError``, ``WeatherUnavailableError`` or
    ``ObservedInputsIncompleteError`` (all ``TaskUnavailableError``) instead of
    degrading where no substitute exists.
    """
    return predict_prepared(
        model, prepare_inputs(task, model, runtime, as_of=as_of, horizon_hours=horizon_hours)
    )


def prepare_inputs(
    task: TaskDefinition,
    model: DeclaredModel,
    runtime: TaskRuntime,
    *,
    as_of: datetime,
    horizon_hours: int | None,
) -> PreparedInputs:
    """Read and admit the inputs ``model`` declares, as ``predict_task`` does before predicting.

    Raises what ``ServingAnchor.resolve`` and ``ServingAnchor.prepare`` raise.
    """
    inputs = serving_inputs(model)
    return ServingAnchor.resolve(task, runtime, as_of=as_of).prepare(
        inputs, horizon_hours=horizon_hours
    )


def predict_prepared(model: DeclaredModel, prepared: PreparedInputs) -> PredictionOutcome:
    """Predict on inputs ``ServingAnchor.prepare`` read; ``model`` must declare those same inputs."""
    inputs = prepared.inputs
    if serving_inputs(model) != inputs:
        raise ValueError("The model declares other inputs than the prepared ones")
    predictions = model.predict(prepared.data)
    weather = _weather_path(inputs).align(predictions, prepared.weather)
    return PredictionOutcome(
        subject=prepared.subject,
        load_anchor=prepared.data.anchor,
        mode=weather.mode,
        predictions=predictions,
        weather=weather.dataframe[[DATETIME_COL, *inputs.weather.fields]],
        inputs=weather.inputs,
    )


@dataclass(frozen=True)
class PreparedInputs:
    """Prediction inputs read and admitted at one ``ServingAnchor``.

    Any model declaring the same ``inputs`` can predict on them, so a caller predicting
    several models at one forecast time reads the stores once per distinct ``inputs``.
    """

    subject: str
    inputs: ServingInputs
    data: PredictionData
    weather: WeightedWeather


@dataclass(frozen=True)
class ServingAnchor:
    """A forecast time ``as_of`` and the load anchor serving predicts from then.

    Get one from ``resolve``, which refuses an anchor serving would refuse; callers check
    nothing more. Everything it reads is known by ``as_of``.
    """

    task: TaskDefinition
    runtime: TaskRuntime
    as_of: datetime
    load_anchor: pd.Timestamp

    @classmethod
    def resolve(
        cls, task: TaskDefinition, runtime: TaskRuntime, *, as_of: datetime
    ) -> ServingAnchor:
        """Take the newest load hour known at ``as_of``, which has no substitute.

        Raises ``MissingLoadHistoryError`` without any, and ``StaleLoadAnchorError`` when it
        lags ``as_of`` by more than the task allows.
        """
        latest = _latest_target(task, runtime.hourly_actual_load, as_of, known_by=as_of)
        load_anchor = pd.Timestamp(latest.hour)
        max_lag_hours = task.stale_anchor_max_lag_hours
        if is_stale_load_anchor(load_anchor, pd.Timestamp(as_of), max_lag_hours):
            raise StaleLoadAnchorError(
                f"Stale load anchor: latest actual load at {load_anchor.isoformat()} lags request "
                f"time {pd.Timestamp(as_of).isoformat()} by more than {max_lag_hours} hours."
            )
        return cls(task, runtime, as_of, load_anchor)

    def hours_through(self, target: pd.Timestamp) -> int:
        """Hours from the load anchor through the ``target`` hour."""
        return int((target - self.load_anchor) // ONE_HOUR)

    def last_lead_hour(self, max_horizon_hours: int) -> int:
        """The last lead hour serving reaches when it predicts ``max_horizon_hours`` hours.

        Lead hours count from the hour holding ``as_of``, the horizon from the load anchor,
        so each hour the anchor is behind costs one.
        """
        return max_horizon_hours - self.hours_through(pd.Timestamp(floor_to_hour(self.as_of)))

    def load_history(self, lookback_hours: int) -> pd.DataFrame:
        """The task's load from ``lookback_hours`` before the load anchor through it."""
        return _fetch_target(
            self.task,
            self.runtime.hourly_actual_load,
            start=_lookback_start(self.load_anchor, lookback_hours),
            through=self.load_anchor,
            known_by=self.as_of,
        )

    def prepare(self, inputs: ServingInputs, *, horizon_hours: int | None) -> PreparedInputs:
        """Read ``inputs`` and pass them through the prediction input gate; needs no model.

        ``horizon_hours`` depends on the weather ``inputs`` reads, and always counts from
        the load anchor, not from ``as_of``:

        - Forecast weather: the hours after the load anchor to predict. Required; ``None``
          raises ``ValueError``.
        - Observed weather: the latest hours up to the load anchor to score; ``None`` scores
          every hour the lookback supports.

        Load is judged before any weather is read. Raises ``InsufficientLoadHistoryError``
        or ``WeatherUnavailableError``.
        """
        requirements, subject = inputs.requirements, self.task.subject
        history = self.load_history(requirements.lookback_hours)
        require_load_coverage(requirements, anchor=self.load_anchor, load=history, subject=subject)
        weather = _weather_path(inputs).read(self, inputs, horizon_hours)
        data = admit_prediction_inputs(
            requirements,
            anchor=self.load_anchor,
            load=history,
            weather=weather.dataframe,
            weather_fields=inputs.weather.fields,
            horizon_hours=horizon_hours,
            subject=subject,
        )
        return PreparedInputs(subject, inputs, data, weather)


@dataclass(frozen=True)
class _WeatherPath:
    """How one weather input is read before predicting and matched to prediction rows after.

    Readiness asks for ``readiness_horizon_hours`` and passes the prepared inputs
    through ``probe``, which raises ``TaskUnavailableError`` when they cannot serve.
    """

    read: Callable[[ServingAnchor, ServingInputs, int | None], WeightedWeather]
    align: Callable[[pd.DataFrame, WeightedWeather], WeightedWeather]
    readiness_horizon_hours: int
    probe: Callable[[TaskModel, PredictionData, WeightedWeather], WeightedWeather]


def _weather_path(inputs: ServingInputs) -> _WeatherPath:
    return _WEATHER_PATHS[inputs.requirements.weather]


def _lookback_start(load_anchor: pd.Timestamp, lookback_hours: int) -> pd.Timestamp:
    """The first hour serving reads load, and observed weather, from."""
    return load_anchor - timedelta(hours=lookback_hours)


def _resolve_future_weather(
    at: ServingAnchor, inputs: ServingInputs, horizon_hours: int | None
) -> WeightedWeather:
    """Forecasts (or degraded fallbacks) for the hours after the anchor at every reference point.

    The one place a reference point's lack of weather coverage becomes the task's
    ``WeatherUnavailableError``, so ``data/`` never depends on the task layer.
    """
    if horizon_hours is None:
        raise ValueError("Forecast-weather prediction needs an explicit horizon_hours")
    fields = inputs.weather.fields
    try:
        resolutions = [
            PointResolution(
                point.location.alias,
                point.weight,
                resolve_weather(
                    at.runtime.cwa_weather,
                    reference_point=point.location,
                    start_time=at.load_anchor + timedelta(hours=1),
                    horizon_hours=horizon_hours,
                    as_of=at.as_of,
                    fields=fields,
                ),
            )
            for point in inputs.weather.reference_points
        ]
    except WeatherCoverageError as error:
        raise WeatherUnavailableError(str(error)) from error
    return weighted_resolution(resolutions, fields)


def _observed_weather_until(
    at: ServingAnchor, inputs: ServingInputs, _horizon_hours: int | None
) -> WeightedWeather:
    """Station observations over the load history; observed tasks never degrade (mode normal).

    Observations are already known at the anchor, so no forecast release or
    fallback applies; each row's source records when it was observed.
    """
    weather = inputs.weather
    start = _lookback_start(at.load_anchor, inputs.requirements.lookback_hours)
    points = _observed_points(
        weather, at.runtime, start=start, end=at.load_anchor, known_by=at.as_of
    )
    observed = weighted_observations(points, weather.fields)
    observed = observed.dropna(subset=list(weather.fields), how="all")
    if observed.empty:
        raise WeatherUnavailableError(
            f"No observed weather at {', '.join(weather.aliases)} between "
            f"{start.isoformat()} and {at.load_anchor.isoformat()}."
        )
    observed = observed.assign(
        **{DATETIME_COL: pd.to_datetime(observed[DATETIME_COL]).astype("datetime64[ns]")}
    ).sort_values(DATETIME_COL, ignore_index=True)
    values = point_values_at(points, weather.fields, observed[DATETIME_COL])
    hour_inputs = tuple(
        _observation_inputs(hour_values, observed_at)
        for hour_values, observed_at in zip(values, observed[DATETIME_COL], strict=True)
    )
    return WeightedWeather(dataframe=observed, inputs=hour_inputs)


def _observed_weather_at(predictions: pd.DataFrame, observed: WeightedWeather) -> WeightedWeather:
    """Keep, for each scored hour, the latest observation at or before it.

    That is the observation the task type's window used for its end hour, and it
    gives the service one weather row and source per prediction row, in order.
    """
    if predictions.empty:
        raise ObservedInputsIncompleteError(
            "No complete observed window ends within the requested hours; "
            "observed load or weather has gaps."
        )
    scored = pd.DataFrame(
        {DATETIME_COL: pd.to_datetime(predictions[DATETIME_COL]).astype("datetime64[ns]")}
    )
    positions = observed.dataframe[[DATETIME_COL]].assign(_position=range(len(observed.dataframe)))
    matched = pd.merge_asof(scored, positions, on=DATETIME_COL, direction="backward")
    if matched["_position"].isna().any():
        raise ObservedInputsIncompleteError("A scored hour precedes every delivered observation.")
    rows = matched["_position"].astype(int).tolist()
    aligned = observed.dataframe.iloc[rows].assign(**{DATETIME_COL: scored[DATETIME_COL].values})
    return WeightedWeather(dataframe=aligned.reset_index(drop=True), inputs=observed.rows(rows))


def _forecast_weather_as_delivered(
    _predictions: pd.DataFrame, weather: WeightedWeather
) -> WeightedWeather:
    """Forecast-weather task types already return one row per delivered weather hour."""
    return weather


def _forecast_weather_covers_horizon(
    _model: TaskModel, _data: PredictionData, weather: WeightedWeather
) -> WeightedWeather:
    """The gate already proved every target hour has weather; predicting adds nothing."""
    return weather


def _observed_window_scores(
    model: TaskModel, data: PredictionData, weather: WeightedWeather
) -> WeightedWeather:
    """Observed gaps only show once the task type builds its window, so score the latest hour."""
    return _observed_weather_at(model.predict(data), weather)


_WEATHER_PATHS = {
    WeatherInput.FORECAST: _WeatherPath(
        read=_resolve_future_weather,
        align=_forecast_weather_as_delivered,
        readiness_horizon_hours=MAX_HORIZON_HOURS,
        probe=_forecast_weather_covers_horizon,
    ),
    WeatherInput.OBSERVED: _WeatherPath(
        read=_observed_weather_until,
        align=_observed_weather_at,
        readiness_horizon_hours=1,
        probe=_observed_window_scores,
    ),
}


def _observation_inputs(
    values: Mapping[str, Mapping[str, float | None]], observed_at: pd.Timestamp
) -> HourInputs:
    """Weighted observations exist only where every point observed that same hour."""
    source = WeatherValueSource.observed(observed_at)
    return {
        field: {alias: PointInput(value, source) for alias, value in by_alias.items()}
        for field, by_alias in values.items()
    }


# --- Shared I/O ----------------------------------------------------------------------------


def _latest_target(
    task: TaskDefinition,
    hourly_actual_load: HourlyActualLoadStore,
    as_of: datetime,
    *,
    known_by: datetime | None,
) -> HourlyLoadObservation:
    """The newest derived target hour at or before ``as_of`` and written by ``known_by``.

    Its absence has no substitute.
    """
    latest = hourly_actual_load.latest_observation(as_of, known_by=known_by, subject=task.subject)
    if latest is None:
        raise MissingLoadHistoryError(
            f"No persisted {task.subject} load history at or before "
            f"{pd.Timestamp(as_of).isoformat()}."
        )
    return latest


def _fetch_target(
    task: TaskDefinition,
    hourly_actual_load: HourlyActualLoadStore,
    *,
    start: datetime | None,
    through: datetime,
    known_by: datetime | None,
) -> pd.DataFrame:
    """Read the task's target series from ``start`` through the hour holding ``through``.

    Training (through ``as_of``) and serving (through the anchor) both include their
    end hour; this is the one place that turns that into the store's half-open window,
    ending at the next hour. Flooring first keeps out the hour after a mid-hour ``as_of``.
    """
    end = floor_to_hour(through) + ONE_HOUR
    load = hourly_actual_load.series(start=start, end=end, known_by=known_by, subject=task.subject)
    return load.assign(**{SUBJECT_COL: task.subject})[TARGET_COLUMNS]


def _training_window_start(max_training_hours: int | None, as_of: datetime) -> datetime | None:
    """First hour of the ``max_training_hours`` ending at the hour holding ``as_of``; None reads all."""
    if max_training_hours is None:
        return None
    return floor_to_hour(as_of) + ONE_HOUR - timedelta(hours=max_training_hours)


def _validation_start(times: pd.Series) -> pd.Timestamp:
    """The shared out-of-time split: target hours in the ``VALIDATION_WINDOW`` ending at the last one validate.

    The window is the evaluation gate's (ADR-0020 §2.3), so a model's training cutoff
    falls before it and the gate can score the platform's result on the same days.
    """
    return pd.Timestamp(pd.to_datetime(times).max()) - VALIDATION_WINDOW + ONE_HOUR
