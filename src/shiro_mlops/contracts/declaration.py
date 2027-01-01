"""The declaration of an artifact: ``declaration.json`` beside a task type's native model files.

An artifact is a model directory holding one declaration and the task type's native,
non-executable model files (ADR-0019 §2.1). The declaration has seven sections in this
order: identity, feature recipe, inputs, task type parameters, maximum horizon,
training cutoff and provenance. It holds data only. Lookback and ``history_coverage``
are not declared: the task type derives them from the feature recipe.

This module is only the schema of format version 1. Writing and reading an artifact
live in ``src/shiro_mlops/ml_tasks/artifact.py``; the names a declaration may use come
from the feature vocabulary (``src/shiro_mlops/contracts/vocabulary.py``), the input
catalog (``src/shiro_mlops/contracts/input_catalog.py``) and the output contracts
(``src/shiro_mlops/contracts/output_contracts.py``).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from shiro_mlops.contracts.input_catalog import WeatherInput
from shiro_mlops.core.sha256 import SHA256_PATTERN

DECLARATION_FILE = "declaration.json"
FORMAT_VERSION = 1
WEIGHT_SUM_TOLERANCE = 1e-6
"""Float slack on a weight sum: decimal weights such as 0.45, 0.3, 0.25 need not add to 1."""
COMMIT_PATTERN = r"^[0-9a-f]{40}$"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DeclaredFeature(_Section):
    """One entry of the feature recipe: a feature kind of the vocabulary and its parameters."""

    kind: str
    params: dict[str, Any] = Field(default_factory=dict)


class DeclaredSeries(_Section):
    """The target series the model reads history of: an input catalog series for one subject."""

    name: str
    subject: str


class DeclaredReferencePoint(_Section):
    """A weather reference point of the input catalog and its share of the weighted weather."""

    alias: str
    weight: float = Field(gt=0.0)


class DeclaredWeather(_Section):
    """Weather the model reads: whether forecast or observed, which fields, and where."""

    mode: WeatherInput
    fields: tuple[str, ...] = Field(min_length=1)
    reference_points: tuple[DeclaredReferencePoint, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _weights_combine_into_one_value(self) -> DeclaredWeather:
        aliases = [point.alias for point in self.reference_points]
        if len(set(aliases)) != len(aliases):
            raise ValueError("a weather reference point is listed more than once")
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("a weather field is listed more than once")
        total = sum(point.weight for point in self.reference_points)
        if not math.isclose(total, 1.0, abs_tol=WEIGHT_SUM_TOLERANCE):
            raise ValueError(f"reference point weights must sum to 1, got {total}")
        return self


class DeclaredInputs(_Section):
    """Raw inputs the platform supplies to the model, each named in the input catalog."""

    series: DeclaredSeries
    weather: DeclaredWeather
    calendars: tuple[str, ...] = ()


class PlatformProvenance(_Section):
    """Trained by the platform at ``as_of``.

    ``commit`` is the commit of the newest worktree update record when the platform
    trained it (``WorktreeUpdateStore.latest_commit()``); ``None`` before the first.
    """

    origin: Literal["platform"] = "platform"
    as_of: datetime
    commit: str | None = Field(default=None, pattern=COMMIT_PATTERN)


class HandoffProvenance(_Section):
    """Trained in research on a data freeze and handed off (研究出處)."""

    origin: Literal["handoff"] = "handoff"
    freeze_sha256: str = Field(pattern=SHA256_PATTERN)
    frozen_at: datetime
    source_revision: str = Field(pattern=COMMIT_PATTERN)
    study_directory: str = Field(pattern=r"^lab/\d{4}-\d{2}-\d{2}-[a-z0-9-]+$")


Provenance = Annotated[PlatformProvenance | HandoffProvenance, Field(discriminator="origin")]


class Declaration(_Section):
    """Format version 1 of ``declaration.json``.

    Fields follow the seven sections in file order: identity (``format_version`` to
    ``task_type``), ``features``, ``inputs``, ``task_type_params``, ``max_horizon_hours``,
    ``training_cutoff`` and ``provenance``.
    """

    format_version: Literal[1]
    task_id: str
    output_contract: str
    task_type: str
    features: tuple[DeclaredFeature, ...] = Field(min_length=1)
    inputs: DeclaredInputs
    task_type_params: dict[str, Any] = Field(default_factory=dict)
    max_horizon_hours: PositiveInt
    training_cutoff: datetime
    provenance: Provenance

    def to_json(self) -> str:
        return self.model_dump_json(indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Declaration:
        """Parse and validate; ``pydantic.ValidationError`` names every schema violation."""
        return cls.model_validate_json(text)


@dataclass(frozen=True)
class ModelRecipe:
    """What a trained model itself decides of its declaration.

    The model reports its task type, feature recipe, the weather it consumes and its task
    type parameters; the writer adds identity, series, reference points, horizon, cutoff
    and provenance.
    """

    task_type: str
    features: tuple[DeclaredFeature, ...]
    weather_mode: WeatherInput
    weather_fields: tuple[str, ...]
    calendars: tuple[str, ...] = ()
    task_type_params: Mapping[str, Any] = field(default_factory=dict)
