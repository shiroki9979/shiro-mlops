"""Writing and reading artifacts: a declaration beside a task type's native model files.

The format has one definition, here and in ``src/shiro_mlops/contracts/declaration.py`` (ADR-0019 §2.2).
Platform training (``platform_artifact``) and research hand-offs
(``write_handoff_artifact``) both build the declaration through this module, which
takes the training cutoff from the training data itself: the last fitted target hour
holding actual load. Nobody passes a cutoff in. A hand-off is refused while the worktree has
uncommitted changes, since its ``source_revision`` must name the code that trained it.

Serving reads an artifact with ``read_artifact`` and derives its inputs with
``serving_inputs``: lookback and history coverage from the declared feature recipe,
weather fields, reference points and weights from the declared inputs. ``[training]``
of the task definition plays no part. ``task_serving_inputs`` answers the same question
before any model exists, for callers about to train one from ``[training]``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from shiro_mlops.contracts import input_catalog
from shiro_mlops.contracts.declaration import (
    DECLARATION_FILE,
    FORMAT_VERSION,
    Declaration,
    DeclaredInputs,
    DeclaredReferencePoint,
    DeclaredSeries,
    DeclaredWeather,
    HandoffProvenance,
    PlatformProvenance,
    Provenance,
)
from shiro_mlops.contracts.output_contracts import get_output_contract
from shiro_mlops.contracts.task_type import (
    DeclaredTaskModel,
    InputRequirements,
    PredictionData,
    TaskModel,
    TrainingData,
)
from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL
from shiro_mlops.data.cwa_client import resolve_cwa_location
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.ml_tasks.definition import (
    TaskDefinition,
    WeatherSpec,
    WeightedReferencePoint,
    require_training,
)
from shiro_mlops.task_types import get_task_type


class UncommittedChangesError(RuntimeError):
    """The worktree has uncommitted changes, so no commit names the code behind a hand-off."""


@dataclass(frozen=True)
class HandoffSource:
    """Where a hand-off was trained: the data freeze and the study directory.

    The hand-off provenance (``HandoffProvenance``) adds the commit, which
    ``write_handoff_artifact`` reads from the checkout instead of taking it from the
    caller. ``study_directory`` is the study's ``lab/<YYYY-MM-DD>-<topic>`` path.
    """

    freeze_sha256: str
    frozen_at: datetime
    study_directory: str

    def provenance(self, source_revision: str) -> HandoffProvenance:
        return HandoffProvenance(
            freeze_sha256=self.freeze_sha256,
            frozen_at=self.frozen_at,
            source_revision=source_revision,
            study_directory=self.study_directory,
        )


@dataclass(frozen=True)
class DeclaredModel:
    """A loaded or freshly trained model and its declaration; saving writes the whole artifact."""

    model: TaskModel
    declaration: Declaration

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return self.model.predict(data)

    def save(self, directory: Path) -> None:
        """Write the task type's native files, then ``declaration.json`` beside them."""
        self.model.save(directory)
        (directory / DECLARATION_FILE).write_text(self.declaration.to_json(), encoding="utf-8")


@dataclass(frozen=True)
class ServingInputs:
    """What serving reads for one model: bounded history, weather mode, and weighted weather."""

    requirements: InputRequirements
    weather: WeatherSpec


def read_artifact(directory: Path) -> DeclaredModel:
    """Parse ``declaration.json`` and load the native files with the task type it names.

    Raises ``pydantic.ValidationError`` for a declaration that does not fit its format
    version, ``UnknownTaskTypeError`` for a task type that is not registered, and
    ``ValueError`` when the native files disagree with the declaration.
    """
    declaration = Declaration.from_json((directory / DECLARATION_FILE).read_text(encoding="utf-8"))
    model = get_task_type(declaration.task_type).load(directory, declaration)
    return DeclaredModel(model, declaration)


def serving_inputs(declared: DeclaredModel) -> ServingInputs:
    """Input requirements and weighted weather of a model, from its declaration alone."""
    declaration = declared.declaration
    weather = declaration.inputs.weather
    unknown = set(weather.fields) - input_catalog.WEATHER_FIELDS
    if unknown:
        raise ValueError(f"Weather fields {sorted(unknown)} are not in the input catalog")
    catalog = input_catalog.reference_points()
    return ServingInputs(
        requirements=get_task_type(declaration.task_type).serving_requirements(declaration),
        weather=WeatherSpec(
            reference_points=tuple(
                WeightedReferencePoint(resolve_cwa_location(catalog, point.alias), point.weight)
                for point in weather.reference_points
            ),
            fields=weather.fields,
        ),
    )


def task_serving_inputs(task: TaskDefinition) -> ServingInputs:
    """What a model platform training fits for ``task`` will declare, without training it.

    Equal to ``serving_inputs`` of that model for every task type
    (``tests/unit/test_task_type_conformance.py``). A model already at hand answers for
    itself: use ``serving_inputs``.
    """
    training = require_training(task)
    return ServingInputs(
        requirements=get_task_type(training.task_type).requirements(training.params),
        weather=training.weather,
    )


def platform_artifact(
    task: TaskDefinition,
    model: TaskModel,
    training_data: TrainingData,
    *,
    as_of: datetime,
    commit: str | None = None,
) -> DeclaredModel:
    """Declare a model platform training fitted on ``training_data`` at ``as_of``.

    Reference points and weights come from ``[training.weather]``, the recipe the
    platform trained with. ``commit`` is the commit the host runs, from the newest
    worktree update record; ``None`` before the first, and for models trained
    outside the platform's runs (tests, lab backtests).
    """
    return _declare(
        task,
        model,
        training_data,
        reference_points=require_training(task).weather.reference_points,
        provenance=PlatformProvenance(as_of=as_of, commit=commit),
    )


def write_handoff_artifact(
    directory: Path,
    model: TaskModel,
    *,
    task: TaskDefinition,
    training_data: TrainingData,
    reference_points: Sequence[WeightedReferencePoint],
    source: HandoffSource,
    checkout: GitCheckout,
) -> DeclaredModel:
    """Write a research-trained model as a hand-off artifact (研究出處) into ``directory``.

    ``reference_points`` are the weighted reference points the study trained with. The
    ``source_revision`` is the checkout's ``HEAD``; ``UncommittedChangesError`` is
    raised before anything is written while the checkout has uncommitted changes.
    """
    changes = checkout.uncommitted_changes()
    if changes:
        raise UncommittedChangesError(
            f"{checkout.directory} has uncommitted changes, so no commit names the code that "
            f"trained this model; commit them before handing it off: {', '.join(changes)}"
        )
    declared = _declare(
        task,
        model,
        training_data,
        reference_points=reference_points,
        provenance=source.provenance(checkout.head()),
    )
    declared.save(directory)
    return declared


def training_cutoff(training_data: TrainingData) -> datetime:
    """The last fitted target hour that holds actual load: the last one before ``validation_start``.

    Validation hours are held out of fitting, so the evaluation gate can score the model
    on them (ADR-0020 §2.3).
    """
    load = training_data.load
    fitted = load[LOAD_MW_COL].notna() & (load[DATETIME_COL] < training_data.validation_start)
    hours = load.loc[fitted, DATETIME_COL]
    if hours.empty:
        raise ValueError("Training data holds no fitted target hour with actual load")
    return pd.Timestamp(hours.max()).to_pydatetime()


def _declare(
    task: TaskDefinition,
    model: TaskModel,
    training_data: TrainingData,
    *,
    reference_points: Sequence[WeightedReferencePoint],
    provenance: Provenance,
) -> DeclaredModel:
    if not isinstance(model, DeclaredTaskModel):
        raise TypeError(f"{type(model).__name__} does not report a recipe to declare")
    recipe = model.recipe()
    declaration = Declaration(
        format_version=FORMAT_VERSION,
        task_id=task.task_id,
        output_contract=task.output_contract,
        task_type=recipe.task_type,
        features=recipe.features,
        inputs=DeclaredInputs(
            series=DeclaredSeries(name=task.target, subject=task.subject),
            weather=DeclaredWeather(
                mode=recipe.weather_mode,
                fields=recipe.weather_fields,
                reference_points=tuple(
                    DeclaredReferencePoint(alias=point.location.alias, weight=point.weight)
                    for point in reference_points
                ),
            ),
            calendars=recipe.calendars,
        ),
        task_type_params=dict(recipe.task_type_params),
        max_horizon_hours=get_output_contract(task.output_contract).max_horizon_hours,
        training_cutoff=training_cutoff(training_data),
        provenance=provenance,
    )
    return DeclaredModel(model, declaration)
