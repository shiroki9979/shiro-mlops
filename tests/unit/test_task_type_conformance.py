"""The conformance suite every task type that writes the artifact format passes (ADR-0019 §4).

One case per declared task type: a platform-trained artifact saved and loaded predicts
the same, writes only non-executable files, predicts the fields of the output contract
it declares, and serves with the input requirements its declaration implies.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from shiro_mlops.tasks.artifact import (
    DeclaredModel,
    platform_artifact,
    read_artifact,
    serving_inputs,
)
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.output_contracts import get_output_contract
from shiro_mlops.tasks.runner import fit_task
from shiro_mlops.tasks.types import DECLARED_TASK_TYPES
from shiro_mlops.tasks.types.base import PredictionData, TrainingData
from tests.helpers import hourly_load_with_weather

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
TRAINING_HOURS = 24 * 21
HORIZON_HOURS = 6
TRAINED_AS_OF = datetime(2026, 9, 21, 0, 5)
NON_EXECUTABLE_SUFFIXES = frozenset({".json", ".txt", ".npz"})
PICKLE_PROTOCOL_PREFIX = b"\x80"


@dataclass(frozen=True)
class ConformanceCase:
    """A task whose ``[training]`` names the task type, and inputs to train and predict with."""

    task: TaskDefinition
    training_data: TrainingData
    prediction_data: PredictionData


def _recursive_regression_case() -> ConformanceCase:
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    params = require_training(shipped).params
    task = replace_training(
        shipped,
        params=params.model_copy(
            update={"model": params.model.model_copy(update={"n_estimators": 20})}
        ),
    )
    load, weather = hourly_load_with_weather(TRAINING_HOURS, LAST_HOUR)
    future = pd.date_range(LAST_HOUR + pd.Timedelta(hours=1), periods=HORIZON_HOURS, freq="h")
    _, future_weather = hourly_load_with_weather(HORIZON_HOURS, future[-1].to_pydatetime())
    return ConformanceCase(
        task=task,
        training_data=TrainingData(
            load=load, weather=weather, validation_start=load["datetime"].iloc[-48]
        ),
        prediction_data=PredictionData(
            anchor=pd.Timestamp(LAST_HOUR),
            load_history=load,
            weather=future_weather,
            horizon_hours=HORIZON_HOURS,
        ),
    )


CASES = {"recursive_regression": _recursive_regression_case}


def test_every_declared_task_type_has_a_conformance_case() -> None:
    assert sorted(CASES) == sorted(DECLARED_TASK_TYPES)


@pytest.fixture(scope="module", params=sorted(CASES))
def case(request: pytest.FixtureRequest) -> ConformanceCase:
    return CASES[request.param]()


@pytest.fixture(scope="module")
def artifact(case: ConformanceCase) -> DeclaredModel:
    trained = fit_task(case.task, case.training_data)
    return platform_artifact(case.task, trained.model, case.training_data, as_of=TRAINED_AS_OF)


def test_a_saved_artifact_loads_back_and_predicts_the_same(
    case: ConformanceCase, artifact: DeclaredModel, tmp_path: Path
) -> None:
    artifact.save(tmp_path / "artifact")

    reloaded = read_artifact(tmp_path / "artifact")

    assert reloaded.declaration == artifact.declaration
    pd.testing.assert_frame_equal(
        reloaded.predict(case.prediction_data), artifact.predict(case.prediction_data)
    )


def test_an_artifact_holds_only_non_executable_files(
    artifact: DeclaredModel, tmp_path: Path
) -> None:
    directory = tmp_path / "artifact"
    artifact.save(directory)

    files = sorted(directory.rglob("*"))

    assert directory / DECLARATION_FILE in files
    assert all(path.is_file() for path in files)
    assert {path.suffix for path in files} <= NON_EXECUTABLE_SUFFIXES
    assert not any(path.read_bytes().startswith(PICKLE_PROTOCOL_PREFIX) for path in files)


def test_predictions_carry_the_fields_of_the_declared_output_contract(
    case: ConformanceCase, artifact: DeclaredModel
) -> None:
    contract = get_output_contract(artifact.declaration.output_contract)

    predictions = artifact.predict(case.prediction_data)

    assert artifact.declaration.output_contract == case.task.output_contract
    assert list(predictions.columns) == list(contract.item.model_fields)
    assert len(predictions) == HORIZON_HOURS
    assert predictions.notna().all().all()


def test_input_requirements_follow_the_declaration_not_the_task_definition(
    case: ConformanceCase, artifact: DeclaredModel, tmp_path: Path
) -> None:
    artifact.save(tmp_path / "artifact")
    reloaded = read_artifact(tmp_path / "artifact")
    training = require_training(case.task)
    task_type = DECLARED_TASK_TYPES[training.task_type]

    inputs = serving_inputs(reloaded)

    assert inputs.requirements == task_type.serving_requirements(reloaded.declaration)
    assert inputs.requirements == task_type.requirements(training.params)
    declared_weather = reloaded.declaration.inputs.weather
    assert inputs.weather.fields == declared_weather.fields
    assert inputs.weather.aliases == tuple(
        point.alias for point in declared_weather.reference_points
    )
