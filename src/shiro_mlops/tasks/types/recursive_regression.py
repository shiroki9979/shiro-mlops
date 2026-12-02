"""Recursive regression task type: LightGBM one-step model rolled forward over a horizon.

The recursive strategy (ADR-0003) applies only to tasks of this type. A model is an
artifact (ADR-0019 §2.1): ``declaration.json`` beside LightGBM's native text format
``model.txt`` (ADR-0010). The declaration's feature recipe alone decides the features,
lookback and weather of inference; the booster's own feature names must match it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL, LOCATION_COL, SUBJECT_COL
from shiro_mlops.core.datetime_utils import standardize_taiwan_datetime
from shiro_mlops.features.transformers import (
    CALENDAR_COLUMNS,
    DAY_OFF_COL,
    build_feature_pipeline,
    create_calendar_features,
)
from shiro_mlops.features.vocabulary import (
    CALENDAR,
    DAY_OFF,
    LOAD_LAG,
    LOAD_ROLLING,
    WEATHER,
    LoadLagParams,
    LoadRollingParams,
    WeatherParams,
    feature_params,
)
from shiro_mlops.models.evaluator import evaluate_forecast
from shiro_mlops.tasks.declaration import Declaration, DeclaredFeature, ModelRecipe
from shiro_mlops.tasks.input_catalog import TAIWAN_HOLIDAYS
from shiro_mlops.tasks.output_contracts import LOAD_CURVE
from shiro_mlops.tasks.types.base import (
    HistoryCoverage,
    InputRequirements,
    PredictionData,
    Trained,
    TrainingData,
    WeatherInput,
    split_at_validation,
)
from shiro_mlops.tasks.types.lightgbm_common import (
    LIGHTGBM_BASE_PARAMS,
    MODEL_FILE,
    LightGBMParams,
)

if TYPE_CHECKING:
    import lightgbm as lgb

TASK_TYPE_NAME = "recursive_regression"
PREDICTION_COL = f"predicted_{LOAD_MW_COL}"
NON_FEATURE_COLUMNS = frozenset({DATETIME_COL, LOAD_MW_COL, LOCATION_COL, SUBJECT_COL})
FIXED_LIGHTGBM_PARAMS: dict[str, Any] = {
    **LIGHTGBM_BASE_PARAMS,
    "objective": "regression",
    "metric": "rmse",
}
FEATURE_KINDS = frozenset(
    {CALENDAR.name, DAY_OFF.name, WEATHER.name, LOAD_LAG.name, LOAD_ROLLING.name}
)
REQUIRED_FEATURE_KINDS = frozenset({CALENDAR.name, LOAD_LAG.name, LOAD_ROLLING.name})


class RecursiveRegressionParams(BaseModel):
    """``[training.params]``: the feature recipe and hyperparameters platform training uses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lags: list[PositiveInt] = Field(min_length=1)
    rolling_windows: list[PositiveInt] = Field(min_length=1)
    # 放假日特徵（GLOSSARY）：依各小時自身日期判定，預設關閉以維持既有特徵集。
    day_off: bool = False
    model: LightGBMParams

    @property
    def lookback_hours(self) -> int:
        """History each recursive step needs for its longest lag or rolling window."""
        return max(*self.lags, *self.rolling_windows)


class RecursiveRegressionTaskTypeParams(BaseModel):
    """The declaration's ``task_type_params``: the recursive strategy has no operating point."""

    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True)
class _Recipe:
    """The features one recursive step computes; list order decides nothing."""

    lags: tuple[int, ...]
    rolling_windows: tuple[int, ...]
    day_off: bool
    weather_columns: tuple[str, ...]

    @property
    def lookback_hours(self) -> int:
        return max(*self.lags, *self.rolling_windows)

    def features(self) -> tuple[DeclaredFeature, ...]:
        recipe = [DeclaredFeature(kind=CALENDAR.name)]
        if self.day_off:
            recipe.append(DeclaredFeature(kind=DAY_OFF.name))
        if self.weather_columns:
            recipe.append(
                DeclaredFeature(kind=WEATHER.name, params={"fields": list(self.weather_columns)})
            )
        recipe += [
            DeclaredFeature(kind=LOAD_LAG.name, params={"hours": list(self.lags)}),
            DeclaredFeature(kind=LOAD_ROLLING.name, params={"windows": list(self.rolling_windows)}),
        ]
        return tuple(recipe)

    def columns(self) -> frozenset[str]:
        """Feature columns the recipe yields, named as ``features/transformers.py`` names them."""
        return frozenset(
            (
                *CALENDAR_COLUMNS,
                *([DAY_OFF_COL] if self.day_off else []),
                *self.weather_columns,
                *(f"{LOAD_MW_COL}_lag_{lag}" for lag in self.lags),
                *(
                    f"{LOAD_MW_COL}_rolling_{statistic}_{window}"
                    for window in self.rolling_windows
                    for statistic in ("mean", "std")
                ),
            )
        )

    @classmethod
    def from_declaration(cls, declaration: Declaration) -> _Recipe:
        """Interpret the declared recipe; ``ValueError`` names what this task type cannot serve."""
        declared: dict[str, BaseModel] = {}
        for feature in declaration.features:
            if feature.kind not in FEATURE_KINDS:
                raise ValueError(
                    f"{TASK_TYPE_NAME} cannot interpret feature kind {feature.kind!r}; it "
                    f"interprets {sorted(FEATURE_KINDS)}"
                )
            if feature.kind in declared:
                raise ValueError(f"feature kind {feature.kind!r} is declared more than once")
            declared[feature.kind] = feature_params(feature.kind, feature.params)
        missing = REQUIRED_FEATURE_KINDS - declared.keys()
        if missing:
            raise ValueError(f"{TASK_TYPE_NAME} needs feature kinds {sorted(missing)}")
        lags, rolling = declared[LOAD_LAG.name], declared[LOAD_ROLLING.name]
        weather = declared.get(WEATHER.name)
        assert isinstance(lags, LoadLagParams) and isinstance(rolling, LoadRollingParams)
        return cls(
            lags=tuple(lags.hours),
            rolling_windows=tuple(rolling.windows),
            day_off=DAY_OFF.name in declared,
            weather_columns=tuple(weather.fields) if isinstance(weather, WeatherParams) else (),
        )


def _requirements(lookback: int) -> InputRequirements:
    # WHY-NOT(lookback): 要求整段 lookback 完整而非只查各步用到的 lag 小時；實際負載無替代來源
    # （GLOSSARY），滾動窗同樣不得以缺值推演，且與回測起點有效性一致。
    return InputRequirements(
        weather=WeatherInput.FORECAST,
        lookback_hours=lookback,
        history_coverage=HistoryCoverage.complete(lookback),
    )


class RecursiveRegression:
    """Task type adapter for recursive multi-step regression."""

    name: ClassVar[str] = TASK_TYPE_NAME
    params_model: ClassVar[type[RecursiveRegressionParams]] = RecursiveRegressionParams
    output_contracts: ClassVar[frozenset[str]] = frozenset({LOAD_CURVE.name})
    feature_kinds: ClassVar[frozenset[str]] = FEATURE_KINDS
    task_type_params_model: ClassVar[type[BaseModel]] = RecursiveRegressionTaskTypeParams
    artifact_files: ClassVar[frozenset[str]] = frozenset({MODEL_FILE})

    def requirements(self, params: RecursiveRegressionParams) -> InputRequirements:
        return _requirements(params.lookback_hours)

    def serving_requirements(self, declaration: Declaration) -> InputRequirements:
        return _requirements(_Recipe.from_declaration(declaration).lookback_hours)

    def train(self, params: RecursiveRegressionParams, data: TrainingData) -> Trained:
        """Engineer features, fit on rows before the split, and evaluate one step ahead after it."""
        features = training_features(params, data)
        training_rows, validation_rows = split_at_validation(features, data.validation_start)
        model = RecursiveRegressionModel.fit(params, training_rows, data.weather_columns)
        return Trained(model=model, metrics=model.evaluate(validation_rows))

    def load(self, directory: Path, declaration: Declaration) -> RecursiveRegressionModel:
        """Read ``model.txt`` and refuse it unless its features are exactly the declared recipe's."""
        # WHY-NOT(lgb): 用到時才 import；lightgbm 4.7.0 在 python -OO 下一 import 就崩潰，
        # 放在模組頂層會讓只讀任務設定的 CLI（smoke check 的 --help）在解析參數前就失敗。
        import lightgbm as lgb

        recipe = _Recipe.from_declaration(declaration)
        RecursiveRegressionTaskTypeParams.model_validate(declaration.task_type_params)
        weather = declaration.inputs.weather
        if weather.mode is not WeatherInput.FORECAST:
            raise ValueError(f"{TASK_TYPE_NAME} predicts from forecast weather, not {weather.mode}")
        undeclared = set(recipe.weather_columns) - set(weather.fields)
        if undeclared:
            raise ValueError(f"Weather features {sorted(undeclared)} are not declared inputs")
        booster = lgb.Booster(model_file=str(directory / MODEL_FILE))
        if set(booster.feature_name()) != recipe.columns():
            raise ValueError(
                f"Model in {directory} has features {sorted(booster.feature_name())}, but its "
                f"declaration's recipe yields {sorted(recipe.columns())}"
            )
        return RecursiveRegressionModel(booster, recipe)


class RecursiveRegressionModel:
    """Fitted LightGBM booster plus the feature recipe it was trained with."""

    def __init__(self, booster: lgb.Booster, recipe: _Recipe):
        self.booster = booster
        self._recipe = recipe
        self.feature_names: list[str] = list(booster.feature_name())

    @property
    def lags(self) -> list[int]:
        return list(self._recipe.lags)

    @property
    def rolling_windows(self) -> list[int]:
        return list(self._recipe.rolling_windows)

    @property
    def day_off(self) -> bool:
        return self._recipe.day_off

    @property
    def weather_columns(self) -> list[str]:
        return list(self._recipe.weather_columns)

    @classmethod
    def fit(
        cls,
        params: RecursiveRegressionParams,
        training_rows: pd.DataFrame,
        weather_columns: Sequence[str],
    ) -> RecursiveRegressionModel:
        # WHY-NOT(lgb): 用到時才 import；lightgbm 4.7.0 在 python -OO 下一 import 就崩潰，
        # 放在模組頂層會讓只讀任務設定的 CLI（smoke check 的 --help）在解析參數前就失敗。
        import lightgbm as lgb

        feature_names = [c for c in training_rows.columns if c not in NON_FEATURE_COLUMNS]
        regressor = lgb.LGBMRegressor(**FIXED_LIGHTGBM_PARAMS, **params.model.model_dump())
        regressor.fit(training_rows[feature_names], training_rows[LOAD_MW_COL])
        recipe = _Recipe(
            lags=tuple(params.lags),
            rolling_windows=tuple(params.rolling_windows),
            day_off=params.day_off,
            weather_columns=tuple(weather_columns),
        )
        return cls(regressor.booster_, recipe)

    def recipe(self) -> ModelRecipe:
        """What the model decides of its declaration: features, forecast weather and calendars."""
        return ModelRecipe(
            task_type=TASK_TYPE_NAME,
            features=self._recipe.features(),
            weather_mode=WeatherInput.FORECAST,
            weather_fields=self._recipe.weather_columns,
            calendars=(TAIWAN_HOLIDAYS,) if self.day_off else (),
        )

    def evaluate(self, validation_rows: pd.DataFrame) -> dict[str, float]:
        """One-step-ahead metrics on validation rows whose lags hold actual load; none without rows."""
        if validation_rows.empty:
            return {}
        predicted = self.booster.predict(validation_rows[self.feature_names])
        return evaluate_forecast(validation_rows[LOAD_MW_COL].to_numpy(), np.asarray(predicted))

    def predict(self, data: PredictionData) -> pd.DataFrame:
        """Roll the one-step model forward, feeding each prediction into later lags."""
        weather = _sorted_by_time(data.weather)
        if data.horizon_hours is not None:
            weather = weather.head(data.horizon_hours)
        step_inputs = create_calendar_features(weather[[DATETIME_COL]], day_off=self.day_off)
        for column in self.weather_columns:
            step_inputs[column] = weather[column].astype(float)
        history = _LoadHistory.from_frame(data.load_history)
        predictions: list[float] = []
        for step in step_inputs.to_dict("records"):
            moment = step[DATETIME_COL]
            step.update(history.features_at(moment, self.lags, self.rolling_windows))
            row = np.array([[step[name] for name in self.feature_names]], dtype=float)
            value = float(self.booster.predict(row)[0])
            history.append(moment, value)
            predictions.append(value)
        return pd.DataFrame({DATETIME_COL: weather[DATETIME_COL], PREDICTION_COL: predictions})

    def save(self, directory: Path) -> None:
        """Write ``model.txt`` only; the artifact writer adds the declaration beside it."""
        directory.mkdir(parents=True, exist_ok=True)
        self.booster.save_model(str(directory / MODEL_FILE))


def training_features(params: RecursiveRegressionParams, data: TrainingData) -> pd.DataFrame:
    """Feature rows that `train` splits at `validation_start`; rows lacking a lag or weather are dropped."""
    # Weather joins by time only: it already comes from the subject's weather reference point.
    return build_feature_pipeline(
        load_df=data.load,
        weather_df=data.weather,
        lags=params.lags,
        windows=params.rolling_windows,
        location_col=SUBJECT_COL,
        day_off=params.day_off,
    )


_HOUR_NS = 3_600_000_000_000


class _LoadHistory:
    """Time-ordered load that yields one hour's lag and rolling features without a full recompute.

    The values match ``create_lag_features`` and ``create_rolling_features``: a lag is the load
    exactly that many hours earlier or missing, and a rolling statistic covers the observed
    loads in ``[moment - window, moment)``. Recomputing those transformers over the whole
    buffer at every step made a 168-hour forecast spend most of its time rebuilding features
    of hours it had already predicted.
    """

    def __init__(self, times: np.ndarray, loads: np.ndarray) -> None:
        self._times = times
        self._loads = loads

    @classmethod
    def from_frame(cls, load_history: pd.DataFrame) -> _LoadHistory:
        times = _nanoseconds(standardize_taiwan_datetime(load_history[DATETIME_COL]))
        order = np.argsort(times, kind="stable")
        loads = load_history[LOAD_MW_COL].to_numpy(dtype=float)
        return cls(times[order], loads[order])

    def append(self, moment: pd.Timestamp, load: float) -> None:
        position = np.searchsorted(self._times, moment.value, side="right")
        self._times = np.insert(self._times, position, moment.value)
        self._loads = np.insert(self._loads, position, load)

    def features_at(
        self, moment: pd.Timestamp, lags: list[int], rolling_windows: list[int]
    ) -> dict[str, float]:
        now = moment.value
        features: dict[str, float] = {}
        for lag in lags:
            features[f"{LOAD_MW_COL}_lag_{lag}"] = self._load_at(now - lag * _HOUR_NS)
        end = np.searchsorted(self._times, now, side="left")
        for window in rolling_windows:
            start = np.searchsorted(self._times, now - window * _HOUR_NS, side="left")
            observed = self._loads[start:end]
            observed = observed[~np.isnan(observed)]
            features[f"{LOAD_MW_COL}_rolling_mean_{window}"] = (
                float(observed.mean()) if observed.size else np.nan
            )
            features[f"{LOAD_MW_COL}_rolling_std_{window}"] = _sample_std(observed)
        return features

    def _load_at(self, instant: int) -> float:
        position = int(np.searchsorted(self._times, instant, side="right")) - 1
        if position < 0 or self._times[position] != instant:
            return np.nan
        return float(self._loads[position])


def _nanoseconds(times: pd.Series) -> np.ndarray:
    return pd.DatetimeIndex(times).as_unit("ns").to_numpy().view(np.int64)


def _sample_std(observed: np.ndarray) -> float:
    """Sample standard deviation as the rolling feature defines it: 0 for a lone observation."""
    if observed.size == 0:
        return np.nan
    if observed.size == 1:
        return 0.0
    return float(observed.std(ddof=1))


def _sorted_by_time(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result[DATETIME_COL] = standardize_taiwan_datetime(result[DATETIME_COL])
    return result.sort_values(DATETIME_COL).reset_index(drop=True)
