"""Task definitions: ``tasks/<task_id>.toml`` read with tomllib and validated in two stages.

Stage one validates the fields every task shares, the optional ``[training]``
table and the optional ``[downstream]`` table; stage two validates ``[health]``
against the named output contract and ``[training.params]`` against the task type
``[training]`` names, which must be able to produce that contract. Only a
``load_curve`` task may set ``downstream.issued_forecast``. ``forecast_view``
requires ``issued_forecast``, and at most one task in the set may name the
Forecast View. Every failure raises ``TaskDefinitionError`` naming the file and
the offending field, so a bad definition stops the process at startup (ADR-0009).
"""

from __future__ import annotations

import math
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StrictBool,
    ValidationError,
    model_validator,
)

from shiro_mlops.contracts.declaration import WEIGHT_SUM_TOLERANCE
from shiro_mlops.contracts.output_contracts import (
    LOAD_CURVE,
    UnknownOutputContractError,
    get_output_contract,
)
from shiro_mlops.data.cwa_client import CWALocation, resolve_cwa_location
from shiro_mlops.task_types import UnknownTaskTypeError, get_task_type

HOURLY_ACTUAL_LOAD_TARGET = "hourly_actual_load"
# 訓練讀測站觀測、預報讀鄉鎮預報；兩者同時提供的欄位才可作為任務的氣象欄位。
WeatherField = Literal["temperature", "relative_humidity"]
Model = TypeVar("Model", bound=BaseModel)
# minute hour day-of-month month day-of-week；只接受數字、*、範圍、步進與逗號清單，
# 為 Dagster 可解析之 cron 的嚴格子集，錯誤得以在載入任務設定時就失敗。
CRON_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
_CRON_PART = re.compile(r"^(?:\*|(\d+)(?:-(\d+))?)(?:/(\d+))?$")


class TaskDefinitionError(ValueError):
    """A task definition file is missing, malformed, or references unknown catalog entries."""

    def __init__(self, path: Path, detail: str):
        super().__init__(f"Invalid task definition {path}: {detail}")
        self.path = path
        self.detail = detail


class TrainingPolicies(BaseModel):
    """Shared-component parameters of platform training; task types must not reimplement these rules.

    ``max_training_hours`` bounds the training window: training reads only that many
    hours of target history ending at ``as_of``; omitted, it reads all history.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_training_hours: PositiveInt
    max_training_hours: PositiveInt | None = None

    @model_validator(mode="after")
    def _window_holds_the_minimum_accumulation(self) -> TrainingPolicies:
        if (
            self.max_training_hours is not None
            and self.max_training_hours < self.min_training_hours
        ):
            raise ValueError(
                f"max_training_hours={self.max_training_hours} is shorter than "
                f"min_training_hours={self.min_training_hours}; the training window could "
                "never hold the history training waits for"
            )
        return self


def _validate_cron(expression: str) -> str:
    fields = expression.split()
    if len(fields) != len(CRON_FIELD_RANGES):
        raise ValueError(
            f"{expression!r} must have five fields: minute hour day-of-month month day-of-week"
        )
    for field, (low, high) in zip(fields, CRON_FIELD_RANGES, strict=True):
        if not all(_is_valid_cron_part(part, low, high) for part in field.split(",")):
            raise ValueError(
                f"{expression!r} has an invalid field {field!r} (allowed {low}-{high})"
            )
    return expression


def _is_valid_cron_part(part: str, low: int, high: int) -> bool:
    match = _CRON_PART.match(part)
    if match is None:
        return False
    start, end, step = match.groups()
    bounds = [int(value) for value in (start, end) if value is not None]
    in_range = all(low <= value <= high for value in bounds)
    ordered = end is None or int(start) <= int(end)
    return in_range and ordered and (step is None or int(step) > 0)


CronExpression = Annotated[str, AfterValidator(_validate_cron)]


class TaskSchedule(BaseModel):
    """Cron expression in Asia/Taipei time for the task's monitoring runs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    monitoring: CronExpression


DEFAULT_GATE_TOLERANCE = 0.05


class GateSettings(BaseModel):
    """The ``[gate]`` table: how the evaluation gate judges this task's platform training results.

    ``tolerance`` is the relative margin by which a platform training result may score
    worse than the platform model and still win (ADR-0020 §2.3).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tolerance: float = Field(default=DEFAULT_GATE_TOLERANCE, ge=0.0, lt=1.0)


class _WeatherSection(BaseModel):
    """Weather reference points with their weights for the task's weighted weather (ADR-0012)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reference_points: list[str] = Field(min_length=1)
    # 單一代表點可省略（權重為 1）；多個代表點必須逐一給權重。
    weights: list[float] | None = None
    fields: list[WeatherField] = Field(min_length=1)

    @model_validator(mode="after")
    def _weights_combine_into_one_value(self) -> _WeatherSection:
        points = self.reference_points
        if len(set(points)) != len(points):
            raise ValueError("a weather reference point is listed more than once")
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("a weather field is listed more than once")
        if self.weights is None:
            if len(points) > 1:
                raise ValueError("multiple weather reference points need weights")
            return self
        if len(self.weights) != len(points):
            raise ValueError("list one weight per reference point")
        if any(weight <= 0.0 for weight in self.weights):
            raise ValueError("every weight must be greater than 0")
        if not math.isclose(sum(self.weights), 1.0, abs_tol=WEIGHT_SUM_TOLERANCE):
            raise ValueError(f"weights must sum to 1, got {sum(self.weights)}")
        return self

    @property
    def point_weights(self) -> list[float]:
        return list(self.weights) if self.weights is not None else [1.0]


class _TrainingSection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_type: str
    schedule: CronExpression
    weather: _WeatherSection
    policies: TrainingPolicies
    params: dict[str, Any]


class DownstreamSettings(BaseModel):
    """The optional ``[downstream]`` table: which platform records this task opts into."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    issued_forecast: StrictBool = False
    forecast_view: StrictBool = False


class _TaskFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    subject: str = Field(min_length=1)
    target: Literal["hourly_actual_load"]
    output_contract: str
    # WHY-NOT(stale_anchor_max_lag_hours): serving 的規則，只能靠釘選上線的任務也需要，不移進 [training]。
    stale_anchor_max_lag_hours: PositiveInt
    schedule: TaskSchedule
    health: dict[str, Any]
    gate: GateSettings = GateSettings()
    training: _TrainingSection | None = None
    downstream: DownstreamSettings = DownstreamSettings()

    @model_validator(mode="after")
    def _only_a_load_curve_may_issue_forecasts(self) -> _TaskFile:
        if self.downstream.issued_forecast and self.output_contract != LOAD_CURVE.name:
            raise ValueError(
                "downstream.issued_forecast: only a load_curve task may issue forecasts; "
                f"this task's output_contract is {self.output_contract!r}"
            )
        return self

    @model_validator(mode="after")
    def _naming_the_forecast_view_requires_issuing_forecasts(self) -> _TaskFile:
        if self.downstream.forecast_view and not self.downstream.issued_forecast:
            raise ValueError(
                "downstream.forecast_view: naming the forecast view requires issued_forecast = true"
            )
        return self


@dataclass(frozen=True)
class WeightedReferencePoint:
    """One weather reference point and its share of the task's weighted weather."""

    location: CWALocation
    weight: float


@dataclass(frozen=True)
class WeatherSpec:
    """The task's weighted weather reference points, resolved against the ingestion catalog."""

    reference_points: tuple[WeightedReferencePoint, ...]
    fields: tuple[str, ...]

    @property
    def aliases(self) -> tuple[str, ...]:
        """Catalog aliases of the reference points, in task definition order."""
        return tuple(point.location.alias for point in self.reference_points)


@dataclass(frozen=True)
class TrainingSpec:
    """The ``[training]`` table: how the platform trains the task; its task type decides how."""

    task_type: str
    schedule: str
    weather: WeatherSpec
    policies: TrainingPolicies
    params: BaseModel


@dataclass(frozen=True)
class TaskDefinition:
    """A validated ML task; ``training`` is ``None`` when the platform does not train it."""

    task_id: str
    subject: str
    target: str
    output_contract: str
    stale_anchor_max_lag_hours: int
    schedule: TaskSchedule
    health: BaseModel
    """Thresholds of the output contract's ``health_model``; the contract owns the rule."""
    training: TrainingSpec | None
    gate: GateSettings = GateSettings()
    downstream: DownstreamSettings = DownstreamSettings()


class TaskNotTrainedError(LookupError):
    """The task has no ``[training]`` table, so nothing describes its inputs or task type."""


def require_training(task: TaskDefinition) -> TrainingSpec:
    """The task's ``[training]`` table; serving reads its inputs and task type from it."""
    if task.training is None:
        raise TaskNotTrainedError(f"Task {task.task_id!r} has no [training] table")
    return task.training


def replace_training(task: TaskDefinition, **changes: Any) -> TaskDefinition:
    """``task`` with fields of its ``[training]`` table replaced, for trying variants in research."""
    return replace(task, training=replace(require_training(task), **changes))


def load_task_definitions(
    directory: Path, catalog: Mapping[str, CWALocation]
) -> dict[str, TaskDefinition]:
    """Load every ``*.toml`` task definition in ``directory``, keyed by task id.

    One invalid file fails the whole set: the task set is never reloaded piecemeal.
    """
    definitions = [load_task_definition(path, catalog) for path in sorted(directory.glob("*.toml"))]
    named = sorted(
        definition.task_id for definition in definitions if definition.downstream.forecast_view
    )
    if len(named) > 1:
        raise TaskDefinitionError(
            directory,
            "downstream.forecast_view: at most one task may name the forecast view; "
            f"conflicting tasks: {', '.join(named)}",
        )
    return {definition.task_id: definition for definition in definitions}


def forecast_view_task(tasks: Mapping[str, TaskDefinition]) -> TaskDefinition | None:
    """The one task that names the Forecast View, or ``None`` when none does."""
    named = [task for task in tasks.values() if task.downstream.forecast_view]
    return named[0] if named else None


def load_task_definition(path: Path, catalog: Mapping[str, CWALocation]) -> TaskDefinition:
    """Load one task definition file and resolve its references."""
    spec = _validate(path, _TaskFile, _read_toml(path))
    if spec.task_id != path.stem:
        raise TaskDefinitionError(
            path, f"task_id: {spec.task_id!r} must match the file name {path.stem!r}"
        )
    try:
        contract = get_output_contract(spec.output_contract)
    except UnknownOutputContractError as error:
        raise TaskDefinitionError(path, f"output_contract: {error}") from error
    training = (
        None
        if spec.training is None
        else _training_spec(path, spec.training, contract.name, catalog)
    )
    return TaskDefinition(
        task_id=spec.task_id,
        subject=spec.subject,
        target=spec.target,
        output_contract=contract.name,
        stale_anchor_max_lag_hours=spec.stale_anchor_max_lag_hours,
        schedule=spec.schedule,
        health=_validate(path, contract.health_model, spec.health, location="health"),
        training=training,
        gate=spec.gate,
        downstream=spec.downstream,
    )


def _training_spec(
    path: Path,
    training: _TrainingSection,
    output_contract: str,
    catalog: Mapping[str, CWALocation],
) -> TrainingSpec:
    try:
        task_type = get_task_type(training.task_type)
    except UnknownTaskTypeError as error:
        raise TaskDefinitionError(path, f"training.task_type: {error}") from error
    if output_contract not in task_type.output_contracts:
        raise TaskDefinitionError(
            path,
            f"training.task_type: task type {task_type.name} cannot produce output contract "
            f"{output_contract!r}; it produces {sorted(task_type.output_contracts)}",
        )
    return TrainingSpec(
        task_type=training.task_type,
        schedule=training.schedule,
        weather=WeatherSpec(
            reference_points=_resolve_reference_points(path, training.weather, catalog),
            fields=tuple(training.weather.fields),
        ),
        policies=training.policies,
        params=_validate(path, task_type.params_model, training.params, location="training.params"),
    )


def build_weather_spec(
    reference_points: Sequence[str],
    weights: Sequence[float] | None,
    fields: Sequence[str],
    catalog: Mapping[str, CWALocation],
) -> WeatherSpec:
    """Validate and resolve weighted weather outside a task file, with the TOML's rules.

    Lets research tools try other reference-point combinations without editing a
    shipped definition. Invalid weights, fields or reference points raise ``ValueError``.
    """
    raw: dict[str, Any] = {"reference_points": list(reference_points), "fields": list(fields)}
    if weights is not None:
        raw["weights"] = list(weights)
    try:
        section = _WeatherSection.model_validate(raw)
    except ValidationError as error:
        raise ValueError(_describe(error, "weather")) from error
    return WeatherSpec(
        reference_points=_weighted_points(section, catalog), fields=tuple(section.fields)
    )


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise TaskDefinitionError(path, str(error)) from error


def _validate(path: Path, model: type[Model], raw: Mapping[str, Any], location: str = "") -> Model:
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        raise TaskDefinitionError(path, _describe(error, location)) from error


def _describe(error: ValidationError, location: str) -> str:
    problems = []
    for issue in error.errors():
        field = ".".join(str(part) for part in (location, *issue["loc"]) if part != "")
        problems.append(f"{field or '<root>'}: {issue['msg']}")
    return "; ".join(problems)


def _resolve_reference_points(
    path: Path, weather: _WeatherSection, catalog: Mapping[str, CWALocation]
) -> tuple[WeightedReferencePoint, ...]:
    try:
        return _weighted_points(weather, catalog)
    except ValueError as error:
        raise TaskDefinitionError(path, f"training.weather.reference_points: {error}") from error


def _weighted_points(
    weather: _WeatherSection, catalog: Mapping[str, CWALocation]
) -> tuple[WeightedReferencePoint, ...]:
    return tuple(
        WeightedReferencePoint(resolve_cwa_location(catalog, name), weight)
        for name, weight in zip(weather.reference_points, weather.point_weights, strict=True)
    )
