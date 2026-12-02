"""The servability check (可服務檢查): can the platform as it is now serve this artifact?

One pure function answers it for research's pre-check and the platform's own check
alike (ADR-0019 §2.7, ADR-0020 §2.7). The artifact is untrusted bytes: the check runs
three stages and a stage with violations stops the next one from running.

1. Static: the directory hash, the files, their size and the declaration, judged
   without executing anything; every violation of the stage is listed at once.
2. Load: the declared task type reads its native files.
3. Trial inference: inputs synthesized from the declaration's input requirements pass
   the prediction input gate, and the model predicts twice from them. No real data.

Each violation carries a rule code (``ServabilityRule``), the path in the declaration
(or the file name) it concerns, and an explanation.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, ValidationError

from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL, SUBJECT_COL
from shiro_mlops.features.vocabulary import FEATURE_KINDS as VOCABULARY
from shiro_mlops.features.vocabulary import feature_params
from shiro_mlops.tasks import input_catalog
from shiro_mlops.tasks.artifact import DeclaredModel
from shiro_mlops.tasks.declaration import DECLARATION_FILE, Declaration, HandoffProvenance
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.model_store import model_directory_sha256
from shiro_mlops.tasks.output_contracts import get_output_contract
from shiro_mlops.tasks.prediction_inputs import admit_prediction_inputs
from shiro_mlops.tasks.types import DECLARED_TASK_TYPES
from shiro_mlops.tasks.types.base import DeclaredTaskType, InputRequirements, WeatherInput

MAX_TOTAL_BYTES = 200 * 1024 * 1024
"""Total size of an artifact's files; a zip-based file (``.npz``) counts uncompressed."""
MAX_DECLARATION_BYTES = 1024 * 1024
"""Larger than any declaration; a bigger ``declaration.json`` is not parsed at all."""


class ServabilityStage(StrEnum):
    """The stages in order; a report names the last stage it ran."""

    STATIC = "static"
    LOAD = "load"
    INFERENCE = "inference"


class ServabilityRule(StrEnum):
    """Rule codes, listed in docs/reference/ml-tasks.md §7."""

    SHA256_MISMATCH = "servability-sha256-mismatch"
    FILE_NOT_ALLOWED = "servability-file-not-allowed"
    SIZE_EXCEEDED = "servability-size-exceeded"
    DECLARATION_SCHEMA = "servability-declaration-schema"
    TASK_MISMATCH = "servability-task-mismatch"
    TASK_TYPE_UNREGISTERED = "servability-task-type-unregistered"
    OUTPUT_CONTRACT_MISMATCH = "servability-output-contract-mismatch"
    FEATURE_KIND_UNSUPPORTED = "servability-feature-kind-unsupported"
    INPUT_NOT_IN_CATALOG = "servability-input-not-in-catalog"
    TASK_TYPE_PARAMS_SCHEMA = "servability-task-type-params-schema"
    HORIZON_TOO_SHORT = "servability-horizon-too-short"
    TRAINING_CUTOFF_AFTER_FREEZE = "servability-training-cutoff-after-freeze"
    SOURCE_REVISION_NOT_ON_DEV = "servability-source-revision-not-on-dev"
    LOAD_FAILED = "servability-load-failed"
    INFERENCE_FAILED = "servability-inference-failed"
    OUTPUT_SHAPE = "servability-output-shape"
    OUTPUT_FIELD_NOT_IN_CONTRACT = "servability-output-field-not-in-contract"
    NONDETERMINISTIC = "servability-nondeterministic"


@dataclass(frozen=True)
class Violation:
    """One broken rule; ``path`` is a declaration path such as ``features[2].kind``, or a file name."""

    rule: ServabilityRule
    path: str
    message: str


@dataclass(frozen=True)
class ServabilityReport:
    """The violations found and the last stage run; servable when there are none."""

    stage: ServabilityStage
    violations: tuple[Violation, ...]

    @property
    def servable(self) -> bool:
        return not self.violations

    @property
    def rules(self) -> tuple[ServabilityRule, ...]:
        return tuple(violation.rule for violation in self.violations)

    def to_json(self) -> str:
        return json.dumps(
            {
                "servable": self.servable,
                "stage": self.stage.value,
                "violations": [
                    {"rule": v.rule.value, "path": v.path, "message": v.message}
                    for v in self.violations
                ],
            },
            ensure_ascii=False,
            indent=2,
        )

    def to_text(self) -> str:
        verdict = "servable" if self.servable else "not servable"
        lines = [f"{verdict} (last stage run: {self.stage.value})"]
        lines += [
            f"- {v.rule.value} at {v.path or '<artifact>'}: {v.message}" for v in self.violations
        ]
        return "\n".join(lines)


def check_servability(
    directory: Path,
    task: TaskDefinition,
    *,
    expected_sha256: str | None = None,
    source_revision_on_dev: Callable[[str], bool] | None = None,
    task_types: Mapping[str, DeclaredTaskType[Any]] = DECLARED_TASK_TYPES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> ServabilityReport:
    """Judge whether ``task`` can serve the artifact in ``directory``.

    ``expected_sha256`` is the directory hash the caller holds for the artifact; on a
    mismatch nothing in the directory is parsed. ``source_revision_on_dev`` answers
    whether a hand-off's ``source_revision`` is on the development branch; research's
    pre-check passes ``None`` and that rule is not judged. ``task_types`` is the task
    type registry.
    """
    if expected_sha256 is not None:
        actual = model_directory_sha256(directory)
        if actual != expected_sha256:
            return _stopped(
                ServabilityStage.STATIC,
                [
                    Violation(
                        ServabilityRule.SHA256_MISMATCH,
                        "",
                        f"directory hash is {actual}, expected {expected_sha256}",
                    )
                ],
            )
    static = _StaticCheck(directory, task, task_types, source_revision_on_dev, max_total_bytes)
    violations = static.run()
    if violations or static.declaration is None or static.task_type is None:
        return _stopped(ServabilityStage.STATIC, violations)
    declaration, task_type = static.declaration, static.task_type
    try:
        declared = DeclaredModel(task_type.load(directory, declaration), declaration)
    except Exception as error:  # WHY-NOT(Exception): 非信任成品的任何例外都是違規
        return _stopped(
            ServabilityStage.LOAD, [Violation(ServabilityRule.LOAD_FAILED, "", _describe(error))]
        )
    return _stopped(ServabilityStage.INFERENCE, _trial_inference(declared, task_type))


def _stopped(stage: ServabilityStage, violations: Iterable[Violation]) -> ServabilityReport:
    return ServabilityReport(stage=stage, violations=tuple(violations))


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _path(location: Sequence[int | str]) -> str:
    """``("features", 2, "kind")`` → ``features[2].kind``."""
    path = ""
    for part in location:
        path += f"[{part}]" if isinstance(part, int) else (f".{part}" if path else str(part))
    return path


def _schema_violations(
    rule: ServabilityRule, error: ValidationError, prefix: Sequence[int | str] = ()
) -> list[Violation]:
    return [
        Violation(rule, _path((*prefix, *detail["loc"])), detail["msg"])
        for detail in error.errors(include_url=False)
    ]


class _StaticCheck:
    """Every static rule, listing all violations; parses nothing but ``declaration.json``."""

    def __init__(
        self,
        directory: Path,
        task: TaskDefinition,
        task_types: Mapping[str, DeclaredTaskType[Any]],
        source_revision_on_dev: Callable[[str], bool] | None,
        max_total_bytes: int,
    ) -> None:
        self.directory = directory
        self.task = task
        self.task_types = task_types
        self.source_revision_on_dev = source_revision_on_dev
        self.max_total_bytes = max_total_bytes
        self.declaration: Declaration | None = None
        self.task_type: DeclaredTaskType[Any] | None = None
        self.violations: list[Violation] = []

    def run(self) -> list[Violation]:
        if not self.directory.is_dir() or self.directory.is_symlink():
            return [
                Violation(
                    ServabilityRule.FILE_NOT_ALLOWED, "", f"{self.directory} is not a directory"
                )
            ]
        self.declaration = self._parse_declaration()
        if self.declaration is not None:
            self.task_type = self._registered_task_type(self.declaration)
            self._check_declaration(self.declaration)
        self._check_files()
        self._check_size()
        return self.violations

    def _flag(self, rule: ServabilityRule, path: str, message: str) -> None:
        self.violations.append(Violation(rule, path, message))

    def _parse_declaration(self) -> Declaration | None:
        path = self.directory / DECLARATION_FILE
        if path.is_symlink() or not path.is_file():
            self._flag(ServabilityRule.DECLARATION_SCHEMA, "", f"no regular {DECLARATION_FILE}")
            return None
        if path.stat().st_size > MAX_DECLARATION_BYTES:
            self._flag(
                ServabilityRule.DECLARATION_SCHEMA,
                "",
                f"{DECLARATION_FILE} exceeds {MAX_DECLARATION_BYTES} bytes",
            )
            return None
        try:
            return Declaration.from_json(path.read_text(encoding="utf-8"))
        except ValidationError as error:
            self.violations += _schema_violations(ServabilityRule.DECLARATION_SCHEMA, error)
        except UnicodeDecodeError as error:
            self._flag(ServabilityRule.DECLARATION_SCHEMA, "", _describe(error))
        return None

    def _registered_task_type(self, declaration: Declaration) -> DeclaredTaskType[Any] | None:
        task_type = self.task_types.get(declaration.task_type)
        if task_type is None:
            self._flag(
                ServabilityRule.TASK_TYPE_UNREGISTERED,
                "task_type",
                f"task type {declaration.task_type!r} is not registered; registered: "
                f"{sorted(self.task_types)}",
            )
        return task_type

    def _check_declaration(self, declaration: Declaration) -> None:
        self._check_identity(declaration)
        self._check_features(declaration)
        self._check_inputs(declaration)
        self._check_task_type_params(declaration)
        self._check_horizon(declaration)
        self._check_provenance(declaration)

    def _check_identity(self, declaration: Declaration) -> None:
        if declaration.task_id != self.task.task_id:
            self._flag(
                ServabilityRule.TASK_MISMATCH,
                "task_id",
                f"declared for task {declaration.task_id!r}, checked for {self.task.task_id!r}",
            )
        if declaration.output_contract != self.task.output_contract:
            self._flag(
                ServabilityRule.OUTPUT_CONTRACT_MISMATCH,
                "output_contract",
                f"declares {declaration.output_contract!r}, the task produces "
                f"{self.task.output_contract!r}",
            )
        elif self.task_type is not None and (
            declaration.output_contract not in self.task_type.output_contracts
        ):
            self._flag(
                ServabilityRule.OUTPUT_CONTRACT_MISMATCH,
                "output_contract",
                f"task type {declaration.task_type!r} produces "
                f"{sorted(self.task_type.output_contracts)}, not {declaration.output_contract!r}",
            )

    def _check_features(self, declaration: Declaration) -> None:
        interpretable = (
            VOCABULARY.keys() if self.task_type is None else self.task_type.feature_kinds
        )
        for index, feature in enumerate(declaration.features):
            if feature.kind not in interpretable:
                self._flag(
                    ServabilityRule.FEATURE_KIND_UNSUPPORTED,
                    _path(("features", index, "kind")),
                    f"feature kind {feature.kind!r} cannot be interpreted; supported: "
                    f"{sorted(interpretable)}",
                )
                continue
            try:
                feature_params(feature.kind, feature.params)
            except ValidationError as error:
                self.violations += _schema_violations(
                    ServabilityRule.DECLARATION_SCHEMA, error, ("features", index, "params")
                )

    def _check_inputs(self, declaration: Declaration) -> None:
        series, weather = declaration.inputs.series, declaration.inputs.weather
        subjects = input_catalog.SERIES.get(series.name)
        if subjects is None:
            self._not_in_catalog(("inputs", "series", "name"), "series", series.name)
        elif series.subject not in subjects:
            self._not_in_catalog(("inputs", "series", "subject"), "subject", series.subject)
        for index, field in enumerate(weather.fields):
            if field not in input_catalog.WEATHER_FIELDS:
                self._not_in_catalog(("inputs", "weather", "fields", index), "weather field", field)
        reference_points = input_catalog.reference_points()
        for index, point in enumerate(weather.reference_points):
            if point.alias not in reference_points:
                self._not_in_catalog(
                    ("inputs", "weather", "reference_points", index, "alias"),
                    "reference point",
                    point.alias,
                )
        for index, calendar in enumerate(declaration.inputs.calendars):
            if calendar not in input_catalog.CALENDARS:
                self._not_in_catalog(("inputs", "calendars", index), "calendar", calendar)

    def _not_in_catalog(self, location: Sequence[int | str], kind: str, name: str) -> None:
        self._flag(
            ServabilityRule.INPUT_NOT_IN_CATALOG,
            _path(location),
            f"{kind} {name!r} is not in the input catalog",
        )

    def _check_task_type_params(self, declaration: Declaration) -> None:
        if self.task_type is None:
            return
        schema: type[BaseModel] = self.task_type.task_type_params_model
        try:
            schema.model_validate(declaration.task_type_params)
        except ValidationError as error:
            self.violations += _schema_violations(
                ServabilityRule.TASK_TYPE_PARAMS_SCHEMA, error, ("task_type_params",)
            )

    def _check_horizon(self, declaration: Declaration) -> None:
        promised = get_output_contract(self.task.output_contract).max_horizon_hours
        if declaration.max_horizon_hours < promised:
            self._flag(
                ServabilityRule.HORIZON_TOO_SHORT,
                "max_horizon_hours",
                f"supports {declaration.max_horizon_hours} hours; output contract "
                f"{self.task.output_contract!r} promises {promised}",
            )

    def _check_provenance(self, declaration: Declaration) -> None:
        provenance = declaration.provenance
        if not isinstance(provenance, HandoffProvenance):
            return
        if declaration.training_cutoff > provenance.frozen_at:
            self._flag(
                ServabilityRule.TRAINING_CUTOFF_AFTER_FREEZE,
                "training_cutoff",
                f"training cutoff {declaration.training_cutoff.isoformat()} is after the "
                f"freeze at {provenance.frozen_at.isoformat()}",
            )
        on_dev = self.source_revision_on_dev
        if on_dev is not None and not on_dev(provenance.source_revision):
            self._flag(
                ServabilityRule.SOURCE_REVISION_NOT_ON_DEV,
                "provenance.source_revision",
                f"commit {provenance.source_revision} is not on the development branch",
            )

    def _allowed_files(self) -> frozenset[str]:
        task_types = self.task_types.values() if self.task_type is None else (self.task_type,)
        return frozenset({DECLARATION_FILE}).union(
            *(task_type.artifact_files for task_type in task_types)
        )

    def _check_files(self) -> None:
        allowed = self._allowed_files()
        for entry in sorted(self.directory.iterdir()):
            if entry.is_symlink():
                problem = "is a symbolic link"
            elif entry.is_dir():
                problem = "is a subdirectory"
            elif entry.name not in allowed:
                problem = f"is not one of the task type's files {sorted(allowed)}"
            else:
                continue
            self._flag(ServabilityRule.FILE_NOT_ALLOWED, entry.name, f"{entry.name} {problem}")

    def _check_size(self) -> None:
        total = sum(
            _unpacked_size(entry)
            for entry in self.directory.iterdir()
            if entry.is_file() and not entry.is_symlink()
        )
        if total > self.max_total_bytes:
            self._flag(
                ServabilityRule.SIZE_EXCEEDED,
                "",
                f"files total {total} bytes unpacked; the limit is {self.max_total_bytes}",
            )


def _unpacked_size(path: Path) -> int:
    """Bytes on disk, or the members' uncompressed sizes for a zip such as ``.npz``.

    Only the zip's central directory is read; nothing is decompressed.
    """
    size = path.stat().st_size
    if not zipfile.is_zipfile(path):
        return size
    try:
        with zipfile.ZipFile(path) as archive:
            return max(size, sum(member.file_size for member in archive.infolist()))
    except zipfile.BadZipFile:
        return size


# --- trial inference -------------------------------------------------------------------------

_SYNTHETIC_WEATHER_BASE = {"temperature": 28.0, "relative_humidity": 75.0}
_SYNTHETIC_LOAD_MW = 30000.0


def _trial_inference(declared: DeclaredModel, task_type: DeclaredTaskType[Any]) -> list[Violation]:
    """Predict twice from synthesized inputs and judge the predictions by the output contract."""
    declaration = declared.declaration
    contract = get_output_contract(declaration.output_contract)
    try:
        requirements = task_type.serving_requirements(declaration)
        data = admit_prediction_inputs(
            requirements,
            **_synthetic_inputs(declaration, requirements, contract.max_horizon_hours),
            horizon_hours=contract.max_horizon_hours,
            subject=declaration.inputs.series.subject,
        )
        first = declared.predict(data)
        second = declared.predict(data)
    except Exception as error:  # WHY-NOT(Exception): 非信任成品的任何例外都是違規
        return [Violation(ServabilityRule.INFERENCE_FAILED, "", _describe(error))]
    violations = _output_violations(
        first,
        contract.item.model_fields,
        expected_rows=(
            contract.max_horizon_hours if requirements.weather is WeatherInput.FORECAST else None
        ),
    )
    if not first.equals(second):
        violations.append(
            Violation(ServabilityRule.NONDETERMINISTIC, "", "two predictions from one input differ")
        )
    return violations


def _synthetic_inputs(
    declaration: Declaration, requirements: InputRequirements, horizon_hours: int
) -> dict[str, Any]:
    """A daily load and weather pattern around the training cutoff; never real data."""
    anchor = pd.Timestamp(declaration.training_cutoff).floor("h")
    history = pd.date_range(end=anchor, periods=requirements.lookback_hours, freq="h")
    load = pd.DataFrame(
        {
            DATETIME_COL: history,
            SUBJECT_COL: declaration.inputs.series.subject,
            LOAD_MW_COL: _SYNTHETIC_LOAD_MW * (1.0 + 0.1 * _daily(history)),
        }
    )
    weather_hours = (
        pd.date_range(anchor + pd.Timedelta(hours=1), periods=horizon_hours, freq="h")
        if requirements.weather is WeatherInput.FORECAST
        else history
    )
    fields = declaration.inputs.weather.fields
    weather = pd.DataFrame(
        {
            DATETIME_COL: weather_hours,
            **{
                field: _SYNTHETIC_WEATHER_BASE.get(field, 0.0) + 4.0 * _daily(weather_hours)
                for field in fields
            },
        }
    )
    return {"anchor": anchor, "load": load, "weather": weather, "weather_fields": fields}


def _daily(hours: pd.DatetimeIndex) -> np.ndarray:
    return np.sin(2 * np.pi * hours.hour.to_numpy() / 24.0)


def _output_violations(
    predictions: pd.DataFrame, fields: Mapping[str, Any], *, expected_rows: int | None
) -> list[Violation]:
    violations = [
        Violation(
            ServabilityRule.OUTPUT_FIELD_NOT_IN_CONTRACT,
            str(column),
            f"column {column!r} is not a field of the output contract {sorted(fields)}",
        )
        for column in predictions.columns
        if column not in fields
    ]
    shape = []
    missing = [name for name in fields if name not in predictions.columns]
    if missing:
        shape.append(f"missing contract fields {missing}")
    if expected_rows is not None and len(predictions) != expected_rows:
        shape.append(f"{len(predictions)} rows, expected {expected_rows}")
    if expected_rows is None and predictions.empty:
        shape.append("no rows")
    present = [name for name in fields if name in predictions.columns]
    with_missing_values = [name for name in present if predictions[name].isna().any()]
    if with_missing_values:
        shape.append(f"missing values in {with_missing_values}")
    mistyped = [name for name in present if not _fits(predictions[name], fields[name].annotation)]
    if mistyped:
        shape.append(f"wrong types in {mistyped}")
    violations += [Violation(ServabilityRule.OUTPUT_SHAPE, "", problem) for problem in shape]
    return violations


def _fits(column: pd.Series, annotation: Any) -> bool:
    if annotation is bool:
        return pd.api.types.is_bool_dtype(column)
    if annotation is float:
        return pd.api.types.is_numeric_dtype(column) and not pd.api.types.is_bool_dtype(column)
    return pd.api.types.is_datetime64_any_dtype(column) or pd.api.types.is_object_dtype(column)
