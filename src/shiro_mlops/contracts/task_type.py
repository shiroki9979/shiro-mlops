"""Task type seam: pure computation adapters fed with in-memory data by the runner (ADR-0009).

Task types never touch repositories and never see Dagster or Feast:
tests/unit/test_task_type_import_boundary.py rejects direct imports of the data
layer, SQLAlchemy, Dagster and Feast. The runner applies the shared components
(accumulation gate, data retrieval, stale load anchor, weather resolution with
degradation); the prediction input gate (``src/shiro_mlops/ml_tasks/prediction_inputs.py``) then
judges the frames, so every ``PredictionData`` a task type receives has passed it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, TypeVar, runtime_checkable

import pandas as pd
from pydantic import BaseModel

# WHY-NOT(WeatherInput): 天氣模式屬於輸入目錄；此處重新匯出，沿用既有的匯入路徑。
from shiro_mlops.contracts.input_catalog import WeatherInput as WeatherInput
from shiro_mlops.contracts.vocabulary import feature_params
from shiro_mlops.core.constants import DATETIME_COL

if TYPE_CHECKING:
    from shiro_mlops.contracts.declaration import Declaration, ModelRecipe

P = TypeVar("P", bound=BaseModel)


@dataclass(frozen=True)
class HistoryCoverage:
    """Valid target hours a prediction needs in the ``window_hours`` ending at the anchor."""

    window_hours: int
    min_valid_hours: int

    @classmethod
    def complete(cls, window_hours: int) -> HistoryCoverage:
        """Every hour of the ``window_hours`` ending at the anchor must hold actual load."""
        return cls(window_hours, window_hours)


@dataclass(frozen=True)
class InputRequirements:
    """Inputs a task type needs, so the runner can fetch bounded history."""

    weather: WeatherInput
    lookback_hours: int
    # WHY-NOT(history_coverage): 不給預設值；預設 None 會讓漏寫的任務類型靜默跳過負載 lookback
    # 完整性檢查，以缺值推演。歷史不足時由預測輸入關卡拒絕並回報不可用；明寫 None 表示刻意不檢查，旁邊須註明原因。
    history_coverage: HistoryCoverage | None


@dataclass(frozen=True)
class TrainingData:
    """Training inputs; training always uses observed weather.

    ``load`` holds ``datetime``, ``subject`` and ``load_mw``; ``weather`` holds
    ``datetime`` and the task's weather fields from its weather reference point.
    """

    load: pd.DataFrame
    weather: pd.DataFrame
    # 共用時間切分點：target 時間 >= 此值者為驗證列，各任務類型不得自行切分。
    validation_start: pd.Timestamp

    @property
    def weather_columns(self) -> list[str]:
        """The task's weather fields: every weather column except the time key."""
        return [column for column in self.weather.columns if column != DATETIME_COL]


@dataclass(frozen=True)
class PredictionData:
    """Prediction inputs, delivered only with a fresh load anchor and full weather coverage."""

    anchor: pd.Timestamp
    load_history: pd.DataFrame
    weather: pd.DataFrame
    horizon_hours: int | None


def split_at_validation(
    rows: pd.DataFrame, validation_start: pd.Timestamp
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Rows to fit and rows to validate, by target ``datetime``; no rows to fit is refused.

    Validation may be empty: task types then report no metrics rather than
    placeholders, so the output contract's health rule warns about the unvalidated model.
    """
    is_validation = rows[DATETIME_COL] >= validation_start
    fitting, validation = rows.loc[~is_validation], rows.loc[is_validation]
    if fitting.empty:
        raise ValueError(f"No training rows before validation start {validation_start.isoformat()}")
    return fitting, validation


class TaskModel(Protocol):
    """A trained model that predicts from in-memory data and saves itself natively."""

    def predict(self, data: PredictionData) -> pd.DataFrame: ...

    def save(self, directory: Path) -> None:
        """Write native, non-executable files only (ADR-0010)."""
        ...


@dataclass(frozen=True)
class Trained:
    """A fitted model with its out-of-time validation metrics."""

    model: TaskModel
    metrics: Mapping[str, float]


def declared_feature_params(
    declaration: Declaration,
    *,
    kinds: frozenset[str],
    required: frozenset[str],
) -> dict[str, BaseModel]:
    """Each declared feature kind's validated parameters, keyed by kind.

    ``ValueError`` names a kind the task type cannot interpret, a kind declared twice,
    or a required kind missing.
    """
    declared: dict[str, BaseModel] = {}
    for feature in declaration.features:
        if feature.kind not in kinds:
            raise ValueError(
                f"{declaration.task_type} cannot interpret feature kind {feature.kind!r}; it "
                f"interprets {sorted(kinds)}"
            )
        if feature.kind in declared:
            raise ValueError(f"feature kind {feature.kind!r} is declared more than once")
        declared[feature.kind] = feature_params(feature.kind, feature.params)
    missing = required - declared.keys()
    if missing:
        raise ValueError(f"{declaration.task_type} needs feature kinds {sorted(missing)}")
    return declared


def require_declared_weather(
    declaration: Declaration, mode: WeatherInput, weather_columns: Sequence[str]
) -> None:
    """Refuse another weather mode, or weather features the declared inputs do not supply."""
    weather = declaration.inputs.weather
    if weather.mode is not mode:
        raise ValueError(
            f"{declaration.task_type} predicts from {mode.value} weather, not {weather.mode.value}"
        )
    undeclared = set(weather_columns) - set(weather.fields)
    if undeclared:
        raise ValueError(f"Weather features {sorted(undeclared)} are not declared inputs")


class TaskType(Protocol[P]):
    """How one family of tasks builds features, trains and predicts.

    ``output_contracts`` names the output contracts (``src/shiro_mlops/contracts/output_contracts.py``)
    whose fields its predictions carry; the contract, not the task type, scores
    them and judges health, so the metrics ``train`` reports are diagnostics the
    contract's health rule reads by name. ``requirements`` derives the inputs of
    ``[training.params]``, the recipe platform training and research try out.

    Its models are artifacts: a declaration beside native model files.
    ``feature_kinds`` names the kinds of the feature vocabulary
    (``src/shiro_mlops/contracts/vocabulary.py``) it can interpret; ``task_type_params_model`` is the
    schema of the declaration's ``task_type_params``; ``artifact_files`` names the
    native files its artifacts may hold beside ``declaration.json``, and the
    servability check rejects any other file. Its inference is decided by the
    declaration alone, never by ``[training]``.
    """

    name: ClassVar[str]
    params_model: ClassVar[type[P]]
    output_contracts: ClassVar[frozenset[str]]
    feature_kinds: ClassVar[frozenset[str]]
    artifact_files: ClassVar[frozenset[str]]
    task_type_params_model: ClassVar[type[BaseModel]]

    def requirements(self, params: P) -> InputRequirements: ...

    def train(self, params: P, data: TrainingData) -> Trained: ...

    def serving_requirements(self, declaration: Declaration) -> InputRequirements:
        """Lookback and history coverage derived from the declared feature recipe."""
        ...

    def load(self, directory: Path, declaration: Declaration) -> TaskModel:
        """Read the native model files the declaration describes; ``ValueError`` when they disagree."""
        ...


@runtime_checkable
class DeclaredTaskModel(TaskModel, Protocol):
    """A trained model of a task type: it reports what it decides of its declaration."""

    def recipe(self) -> ModelRecipe: ...
