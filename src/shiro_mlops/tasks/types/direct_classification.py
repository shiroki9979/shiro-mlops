"""Direct classification task type: one LightGBM classifier answers every lead hour at once.

Produces the high-load alert output contract, whose label definition (the
high-load threshold) it trains on: each row pairs what is known at an
anchor hour (its load, load lags and rolling statistics, and the high-load
threshold) with one target hour's calendar, weather and lead time. Unlike the
recursive strategy, no forecast output is fed back in. A model is an artifact
(ADR-0019 §2.1): ``declaration.json`` beside LightGBM's native text format ``model.txt``
(ADR-0010). The declaration's feature recipe decides the features and lookback of
inference, its ``task_type_params`` the alert probability; the booster's own feature
names must match the recipe.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from sklearn.metrics import f1_score, precision_score, recall_score

from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL
from shiro_mlops.features.transformers import (
    CALENDAR_COLUMNS,
    DAY_OFF_COL,
    create_calendar_features,
)
from shiro_mlops.features.vocabulary import (
    ANCHOR_HIGH_LOAD_THRESHOLD,
    ANCHOR_LOAD,
    ANCHOR_LOAD_LAG,
    ANCHOR_LOAD_ROLLING,
    CALENDAR,
    DAY_OFF,
    LEAD_HOURS,
    WEATHER,
    LoadLagParams,
    LoadRollingParams,
    WeatherParams,
)
from shiro_mlops.tasks.declaration import Declaration, DeclaredFeature, ModelRecipe
from shiro_mlops.tasks.input_catalog import TAIWAN_HOLIDAYS
from shiro_mlops.tasks.output_contracts import HIGH_LOAD_ALERT
from shiro_mlops.tasks.types.base import (
    HistoryCoverage,
    InputRequirements,
    PredictionData,
    Trained,
    TrainingData,
    WeatherInput,
    declared_feature_params,
    require_declared_weather,
    split_at_validation,
)
from shiro_mlops.tasks.types.lightgbm_common import (
    LIGHTGBM_BASE_PARAMS,
    MODEL_FILE,
    LightGBMParams,
    read_booster,
)

if TYPE_CHECKING:
    import lightgbm as lgb

TASK_TYPE_NAME = "direct_classification"
ANCHOR_COL = "anchor"
ANCHOR_LOAD_COL = f"anchor_{LOAD_MW_COL}"
LEAD_HOURS_COL = "lead_hours"
THRESHOLD_COL = "threshold_mw"
LABEL_COL = "is_high_load"
PROBABILITY_COL = "probability"
NON_FEATURE_COLUMNS = frozenset({ANCHOR_COL, DATETIME_COL, LOAD_MW_COL, LABEL_COL})
FIXED_LIGHTGBM_PARAMS: dict[str, Any] = {**LIGHTGBM_BASE_PARAMS, "objective": "binary"}
# WHY-NOT(FEATURE_DTYPE): 不沿用 float64：每個錨點展開 168 列，一年逐時負載即超過百萬列，
# float32 讓特徵表減半；負載數萬 MW 在 float32 下的解析度仍小於 0.01 MW。
FEATURE_DTYPE = np.float32
FEATURE_KINDS = frozenset(
    {
        CALENDAR.name,
        DAY_OFF.name,
        WEATHER.name,
        ANCHOR_LOAD.name,
        ANCHOR_LOAD_LAG.name,
        ANCHOR_LOAD_ROLLING.name,
        ANCHOR_HIGH_LOAD_THRESHOLD.name,
        LEAD_HOURS.name,
    }
)
REQUIRED_FEATURE_KINDS = FEATURE_KINDS - {DAY_OFF.name, WEATHER.name}


class DirectClassificationParams(BaseModel):
    """Anchor feature recipe and model hyperparameters from the task definition.

    The high-load threshold is the output contract's label, not a parameter.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    lags: list[PositiveInt] = Field(min_length=1)
    rolling_windows: list[PositiveInt] = Field(min_length=1)
    # 放假日特徵（GLOSSARY）：依目標小時的日期判定，預設關閉以維持既有特徵集。
    day_off: bool = False
    alert_probability: float = Field(gt=0.0, lt=1.0)
    model: LightGBMParams

    @property
    def lookback_hours(self) -> int:
        """History that covers the threshold window plus the longest lag or rolling window."""
        return _lookback_hours(self.lags, self.rolling_windows)


class DirectClassificationTaskTypeParams(BaseModel):
    """The declaration's ``task_type_params``: the operating point of the alert verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_probability: float = Field(gt=0.0, lt=1.0)


def _lookback_hours(lags: Sequence[int], rolling_windows: Sequence[int]) -> int:
    return HIGH_LOAD_ALERT.label.window_hours + max(*lags, *rolling_windows)


@dataclass(frozen=True)
class _Recipe:
    """What decides a model's rows: anchor lags and rolling windows, day off and weather."""

    lags: tuple[int, ...]
    rolling_windows: tuple[int, ...]
    day_off: bool
    weather_columns: tuple[str, ...]

    @property
    def lookback_hours(self) -> int:
        return _lookback_hours(self.lags, self.rolling_windows)

    def features(self) -> tuple[DeclaredFeature, ...]:
        recipe = [DeclaredFeature(kind=CALENDAR.name)]
        if self.day_off:
            recipe.append(DeclaredFeature(kind=DAY_OFF.name))
        if self.weather_columns:
            recipe.append(
                DeclaredFeature(kind=WEATHER.name, params={"fields": list(self.weather_columns)})
            )
        recipe += [
            DeclaredFeature(kind=ANCHOR_LOAD.name),
            DeclaredFeature(kind=ANCHOR_LOAD_LAG.name, params={"hours": list(self.lags)}),
            DeclaredFeature(
                kind=ANCHOR_LOAD_ROLLING.name, params={"windows": list(self.rolling_windows)}
            ),
            DeclaredFeature(kind=ANCHOR_HIGH_LOAD_THRESHOLD.name),
            DeclaredFeature(kind=LEAD_HOURS.name),
        ]
        return tuple(recipe)

    def columns(self) -> frozenset[str]:
        """Feature columns the recipe yields, named as ``training_rows`` names them."""
        return frozenset(
            (
                ANCHOR_LOAD_COL,
                *(_lag_column(lag) for lag in self.lags),
                *(
                    _rolling_column(statistic, window)
                    for window in self.rolling_windows
                    for statistic in ("mean", "std")
                ),
                THRESHOLD_COL,
                LEAD_HOURS_COL,
                *CALENDAR_COLUMNS,
                *([DAY_OFF_COL] if self.day_off else []),
                *self.weather_columns,
            )
        )

    @classmethod
    def from_params(
        cls, params: DirectClassificationParams, weather_columns: Sequence[str]
    ) -> _Recipe:
        return cls(
            lags=tuple(params.lags),
            rolling_windows=tuple(params.rolling_windows),
            day_off=params.day_off,
            weather_columns=tuple(weather_columns),
        )

    @classmethod
    def from_declaration(cls, declaration: Declaration) -> _Recipe:
        """Interpret the declared recipe; ``ValueError`` names what this task type cannot serve."""
        declared = declared_feature_params(
            declaration, kinds=FEATURE_KINDS, required=REQUIRED_FEATURE_KINDS
        )
        lags, rolling = declared[ANCHOR_LOAD_LAG.name], declared[ANCHOR_LOAD_ROLLING.name]
        weather = declared.get(WEATHER.name)
        assert isinstance(lags, LoadLagParams) and isinstance(rolling, LoadRollingParams)
        return cls(
            lags=tuple(lags.hours),
            rolling_windows=tuple(rolling.windows),
            day_off=DAY_OFF.name in declared,
            weather_columns=tuple(weather.fields) if isinstance(weather, WeatherParams) else (),
        )


def _requirements(recipe: _Recipe) -> InputRequirements:
    return InputRequirements(
        weather=WeatherInput.FORECAST,
        lookback_hours=recipe.lookback_hours,
        history_coverage=HistoryCoverage.complete(HIGH_LOAD_ALERT.label.window_hours),
    )


class DirectClassification:
    """Task type adapter for direct-strategy binary classification over a horizon."""

    name: ClassVar[str] = TASK_TYPE_NAME
    params_model: ClassVar[type[DirectClassificationParams]] = DirectClassificationParams
    output_contracts: ClassVar[frozenset[str]] = frozenset({HIGH_LOAD_ALERT.name})
    feature_kinds: ClassVar[frozenset[str]] = FEATURE_KINDS
    task_type_params_model: ClassVar[type[BaseModel]] = DirectClassificationTaskTypeParams
    artifact_files: ClassVar[frozenset[str]] = frozenset({MODEL_FILE})

    def requirements(self, params: DirectClassificationParams) -> InputRequirements:
        return _requirements(_Recipe.from_params(params, ()))

    def serving_requirements(self, declaration: Declaration) -> InputRequirements:
        return _requirements(_Recipe.from_declaration(declaration))

    def train(self, params: DirectClassificationParams, data: TrainingData) -> Trained:
        """Label every (anchor, lead) pair, fit on targets before the split, evaluate after it."""
        fitting_rows, validation_rows = split_at_validation(
            training_rows(params, data), data.validation_start
        )
        model = DirectClassificationModel.fit(params, fitting_rows, data.weather_columns)
        return Trained(model=model, metrics=model.evaluate(validation_rows))

    def load(self, directory: Path, declaration: Declaration) -> DirectClassificationModel:
        """Read ``model.txt`` and refuse it unless its features are exactly the declared recipe's."""
        recipe = _Recipe.from_declaration(declaration)
        params = DirectClassificationTaskTypeParams.model_validate(declaration.task_type_params)
        require_declared_weather(declaration, WeatherInput.FORECAST, recipe.weather_columns)
        booster = read_booster(directory)
        if set(booster.feature_name()) != recipe.columns():
            raise ValueError(
                f"Model in {directory} has features {sorted(booster.feature_name())}, but its "
                f"declaration's recipe yields {sorted(recipe.columns())}"
            )
        return DirectClassificationModel(
            booster,
            recipe,
            alert_probability=params.alert_probability,
            max_lead_hours=declaration.max_horizon_hours,
        )


class DirectClassificationModel:
    """Fitted LightGBM binary booster, the recipe that shaped its rows, and its operating point."""

    def __init__(
        self,
        booster: lgb.Booster,
        recipe: _Recipe,
        *,
        alert_probability: float,
        max_lead_hours: int,
    ):
        self.booster = booster
        self._recipe = recipe
        self.alert_probability = alert_probability
        self.max_lead_hours = max_lead_hours
        self.feature_names: list[str] = list(booster.feature_name())

    @property
    def weather_columns(self) -> list[str]:
        return list(self._recipe.weather_columns)

    @classmethod
    def fit(
        cls,
        params: DirectClassificationParams,
        rows: pd.DataFrame,
        weather_columns: list[str],
    ) -> DirectClassificationModel:
        if rows[LABEL_COL].nunique() < 2:
            raise ValueError(
                "Training labels contain a single class; the high-load threshold never "
                "separates the training rows, so no classifier can be fitted."
            )
        # WHY-NOT(lgb): 用到時才 import；lightgbm 4.7.0 在 python -OO 下一 import 就崩潰，
        # 放在模組頂層會讓只讀任務設定的 CLI（smoke check 的 --help）在解析參數前就失敗。
        import lightgbm as lgb

        feature_names = [column for column in rows.columns if column not in NON_FEATURE_COLUMNS]
        classifier = lgb.LGBMClassifier(**FIXED_LIGHTGBM_PARAMS, **params.model.model_dump())
        classifier.fit(rows[feature_names], rows[LABEL_COL].astype(int))
        return cls(
            classifier.booster_,
            _Recipe.from_params(params, weather_columns),
            alert_probability=params.alert_probability,
            max_lead_hours=HIGH_LOAD_ALERT.max_horizon_hours,
        )

    def recipe(self) -> ModelRecipe:
        """What the model decides of its declaration: features, forecast weather, alert probability."""
        return ModelRecipe(
            task_type=TASK_TYPE_NAME,
            features=self._recipe.features(),
            weather_mode=WeatherInput.FORECAST,
            weather_fields=self._recipe.weather_columns,
            calendars=(TAIWAN_HOLIDAYS,) if self._recipe.day_off else (),
            task_type_params={"alert_probability": self.alert_probability},
        )

    def evaluate(self, validation_rows: pd.DataFrame) -> dict[str, float]:
        """Precision, recall and F1 of the alert verdict on out-of-time rows; none without rows."""
        if validation_rows.empty:
            return {}
        actual = validation_rows[LABEL_COL].astype(int)
        predicted = self._probabilities(validation_rows) >= self.alert_probability
        return {
            "precision": float(precision_score(actual, predicted, zero_division=0)),
            "recall": float(recall_score(actual, predicted, zero_division=0)),
            "f1": float(f1_score(actual, predicted, zero_division=0)),
        }

    def predict(self, data: PredictionData) -> pd.DataFrame:
        """One row per weather hour, in the weather's order, as the generic endpoint requires."""
        anchor = pd.Timestamp(data.anchor)
        load = _load_series(data.load_history)
        known = _anchor_features(self._recipe, load).loc[[anchor]]
        if known[THRESHOLD_COL].isna().any():
            label = HIGH_LOAD_ALERT.label
            raise ValueError(
                f"Load history has fewer than {label.window_hours} hours in "
                f"the {label.window_days}-day high-load threshold window "
                f"ending at anchor {anchor.isoformat()}"
            )
        targets = pd.DatetimeIndex(pd.to_datetime(data.weather[DATETIME_COL]))
        the_one_anchor = np.zeros(len(targets), dtype=int)
        weather_in_order = np.arange(len(targets))
        rows = _target_rows(
            known,
            the_one_anchor,
            targets,
            _TargetWeather(data.weather[self.weather_columns], weather_in_order),
            self._recipe.day_off,
        )
        _require_trained_leads(rows[LEAD_HOURS_COL].to_numpy(), self.max_lead_hours)
        probability = self._probabilities(rows)
        return pd.DataFrame(
            {
                DATETIME_COL: rows[DATETIME_COL],
                LABEL_COL: [bool(value) for value in probability >= self.alert_probability],
                PROBABILITY_COL: probability,
                THRESHOLD_COL: float(known[THRESHOLD_COL].iloc[0]),
            }
        )

    def _probabilities(self, rows: pd.DataFrame) -> pd.Series:
        return pd.Series(self.booster.predict(rows[self.feature_names]), index=rows.index)

    def save(self, directory: Path) -> None:
        """Write ``model.txt`` only; the artifact writer adds the declaration beside it."""
        directory.mkdir(parents=True, exist_ok=True)
        self.booster.save_model(str(directory / MODEL_FILE))


def training_rows(params: DirectClassificationParams, data: TrainingData) -> pd.DataFrame:
    """Every (anchor, lead 1..the contract's maximum horizon) pair with a covered threshold window, target and weather.

    Columns: ``anchor``, ``datetime`` (target hour), ``lead_hours``, the anchor
    features (including ``threshold_mw``), the target hour's calendar features and
    weather, the target ``load_mw`` and the label ``is_high_load``. Target hours
    without load or without every weather field get no row; missing weather is never
    filled with a constant or a later value.

    Feature columns are ``FEATURE_DTYPE``; ``load_mw`` stays float64 and the label
    compares it with the float64 threshold, so rounding the features never flips a label.
    """
    load = _load_series(data.load)
    recipe = _Recipe.from_params(params, data.weather_columns)
    known = _anchor_features(recipe, load).dropna(subset=[THRESHOLD_COL])
    max_lead_hours = HIGH_LOAD_ALERT.max_horizon_hours
    anchor_position = np.repeat(np.arange(len(known)), max_lead_hours)
    leads = np.tile(np.arange(1, max_lead_hours + 1), len(known))
    targets = pd.DatetimeIndex(known.index)[anchor_position] + pd.to_timedelta(leads, unit="h")
    weather = _by_hour(data.weather.dropna())
    weather_position = weather.index.get_indexer(targets)
    load_position = load.index.get_indexer(targets)
    target_load = np.where(load_position >= 0, load.to_numpy()[load_position], np.nan)
    keep = (weather_position >= 0) & ~np.isnan(target_load)
    rows = _target_rows(
        known,
        anchor_position[keep],
        targets[keep],
        _TargetWeather(weather, weather_position[keep]),
        params.day_off,
    )
    rows[LOAD_MW_COL] = target_load[keep]
    rows[LABEL_COL] = target_load[keep] > known[THRESHOLD_COL].to_numpy()[anchor_position[keep]]
    return rows


def _by_hour(frame: pd.DataFrame) -> pd.DataFrame:
    """Index rows by their hour; when an hour repeats, the last row stands."""
    hourly = frame.assign(**{DATETIME_COL: pd.to_datetime(frame[DATETIME_COL])})
    return hourly.drop_duplicates(DATETIME_COL, keep="last").set_index(DATETIME_COL)


def _load_series(load: pd.DataFrame) -> pd.Series:
    return _by_hour(load)[LOAD_MW_COL].astype(float).sort_index()


def _anchor_features(recipe: _Recipe, load: pd.Series) -> pd.DataFrame:
    """Everything known at each anchor hour; time-based windows never look past the anchor.

    The threshold is the contract's label at the anchor (``HighLoadThreshold.thresholds``);
    anchors without a complete threshold window get none.
    """
    features = pd.DataFrame({ANCHOR_LOAD_COL: load}, index=load.index)
    for lag in recipe.lags:
        lagged = load.reindex(pd.DatetimeIndex(load.index) - pd.Timedelta(hours=lag))
        features[_lag_column(lag)] = lagged.to_numpy()
    for window in recipe.rolling_windows:
        rolling = load.rolling(f"{window}h")
        features[_rolling_column("mean", window)] = rolling.mean()
        features[_rolling_column("std", window)] = rolling.std().fillna(0.0)
    features[THRESHOLD_COL] = HIGH_LOAD_ALERT.label.thresholds(load)
    features.index.name = ANCHOR_COL
    return features


@dataclass(frozen=True)
class _TargetWeather:
    """Weather fields (no time column) and, per row, the position of its target hour in them."""

    fields: pd.DataFrame
    position: np.ndarray


def _target_rows(
    known: pd.DataFrame,
    anchor_position: np.ndarray,
    targets: pd.DatetimeIndex,
    weather: _TargetWeather,
    day_off: bool,
) -> pd.DataFrame:
    """Pair anchors with target hours, adding lead, the target's calendar and its weather.

    Training and prediction both build their rows here, so every feature column is
    ``FEATURE_DTYPE`` on both paths. Columns come straight from position-indexed arrays,
    so each anchor feature is copied once.
    """
    anchors = pd.DatetimeIndex(known.index)[anchor_position]
    columns: dict[str, Any] = {ANCHOR_COL: anchors}
    for column in known.columns:
        columns[column] = _feature(known[column], anchor_position)
    columns[DATETIME_COL] = targets
    lead = (targets - anchors) // pd.Timedelta(hours=1)
    columns[LEAD_HOURS_COL] = np.asarray(lead).astype(FEATURE_DTYPE)
    distinct = targets.unique()
    calendar = create_calendar_features(pd.DataFrame({DATETIME_COL: distinct}), day_off=day_off)
    distinct_position = distinct.get_indexer(targets)
    for column in calendar.columns.drop(DATETIME_COL):
        columns[column] = _feature(calendar[column], distinct_position)
    for column in weather.fields.columns:
        columns[column] = _feature(weather.fields[column], weather.position)
    return pd.DataFrame(columns, copy=False)


def _feature(values: pd.Series, position: np.ndarray) -> np.ndarray:
    """The values at ``position`` as a ``FEATURE_DTYPE`` feature column."""
    return np.take(values.to_numpy(dtype=FEATURE_DTYPE), position)


def _require_trained_leads(leads: np.ndarray, max_lead_hours: int) -> None:
    outside = leads[(leads < 1) | (leads > max_lead_hours)]
    if outside.size:
        raise ValueError(
            f"Target hours at lead {sorted({int(lead) for lead in outside})} fall outside the trained lead "
            f"range 1..{max_lead_hours} hours from the anchor"
        )


def _lag_column(lag: int) -> str:
    return f"{LOAD_MW_COL}_lag_{lag}"


def _rolling_column(statistic: str, window: int) -> str:
    return f"{LOAD_MW_COL}_rolling_{statistic}_{window}"
