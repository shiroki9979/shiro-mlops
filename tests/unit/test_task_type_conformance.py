"""The conformance suite every registered task type passes (ADR-0019 §4).

One case per registered task type: a platform-trained artifact saved and loaded predicts
the same, writes only non-executable files, predicts the fields of the output contract
it declares, serves with the input requirements its declaration implies, which its task
definition alone already gives, passes the servability check, and loads without unpickling anything: the runtime half of the trust
boundary (ADR-0020 §2.7) refuses ``pickle.find_class`` through an audit hook while an
artifact loads. Production processes install no audit hook. Each task type also has a
golden artifact under ``tests/fixtures/artifacts/<task_type>/format_v1`` that still loads
and predicts what it predicted when it was written.
"""

from __future__ import annotations

import json
import pickle
import sys
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from shiro_mlops.contracts.declaration import DECLARATION_FILE
from shiro_mlops.contracts.output_contracts import get_output_contract
from shiro_mlops.contracts.task_type import PredictionData, TrainingData
from shiro_mlops.data.cwa_client import DEFAULT_CWA_LOCATIONS
from shiro_mlops.ml_tasks.artifact import (
    DeclaredModel,
    platform_artifact,
    read_artifact,
    serving_inputs,
    task_serving_inputs,
)
from shiro_mlops.ml_tasks.definition import (
    TaskDefinition,
    build_weather_spec,
    replace_training,
    require_training,
)
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.runner import fit_task
from shiro_mlops.ml_tasks.servability import check_servability
from shiro_mlops.task_types import TASK_TYPES
from tests.helpers import FIXTURES_DIR, hourly_load_with_weather

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
TRAINING_HOURS = 24 * 21
HORIZON_HOURS = 6
TRAINED_AS_OF = datetime(2026, 9, 21, 0, 5)
NON_EXECUTABLE_SUFFIXES = frozenset({".json", ".txt", ".npz"})
PICKLE_PROTOCOL_PREFIX = b"\x80"
GOLDEN_DIR = FIXTURES_DIR / "artifacts"
GOLDEN_FORMAT = "format_v1"
HIGH_LOAD_ALERT_TASK = "high_load_alert"
LOAD_PATTERN_ANOMALY_TASK = "load_pattern_anomaly"
# 門檻窗是輸出契約的 28 日；42 日資料在驗證切分點前後都留有完整門檻窗的錨點。
HIGH_LOAD_ALERT_TRAINING_HOURS = 24 * 42


@dataclass(frozen=True)
class ConformanceCase:
    """A task whose ``[training]`` names the task type, and inputs to train and predict with."""

    task: TaskDefinition
    training_data: TrainingData
    prediction_data: PredictionData


def _with_model(task: TaskDefinition, **model: object) -> TaskDefinition:
    params = require_training(task).params
    return replace_training(
        task, params=params.model_copy(update={"model": params.model.model_copy(update=model)})
    )


def _forecast_case(task: TaskDefinition, training_hours: int) -> ConformanceCase:
    load, weather = hourly_load_with_weather(training_hours, LAST_HOUR)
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


def _recursive_regression_case() -> ConformanceCase:
    task = _with_model(deployed_task(DYNAMIC_HORIZON_FORECAST), n_estimators=20)
    return _forecast_case(task, TRAINING_HOURS)


def _direct_classification_case() -> ConformanceCase:
    task = _with_model(deployed_task(HIGH_LOAD_ALERT_TASK), n_estimators=20)
    return _forecast_case(task, HIGH_LOAD_ALERT_TRAINING_HOURS)


def _unsupervised_reconstruction_case() -> ConformanceCase:
    task = _with_model(deployed_task(LOAD_PATTERN_ANOMALY_TASK), max_iter=50)
    load, weather = hourly_load_with_weather(TRAINING_HOURS, LAST_HOUR)
    return ConformanceCase(
        task=task,
        training_data=TrainingData(
            load=load, weather=weather, validation_start=load["datetime"].iloc[-72]
        ),
        prediction_data=PredictionData(
            anchor=pd.Timestamp(LAST_HOUR),
            load_history=load,
            weather=weather,
            horizon_hours=HORIZON_HOURS,
        ),
    )


CASES = {
    "recursive_regression": _recursive_regression_case,
    "direct_classification": _direct_classification_case,
    "unsupervised_reconstruction": _unsupervised_reconstruction_case,
}


class UnpicklingRefusedError(RuntimeError):
    """An artifact load reached ``pickle.find_class``."""


_refusing_pickle = False


def _refuse_pickle(event: str, args: tuple[object, ...]) -> None:
    if _refusing_pickle and event == "pickle.find_class":
        raise UnpicklingRefusedError(f"unpickling resolved {args}")


# WHY-NOT(removal): audit hook 加上後無法移除，故整個測試行程只裝一個，只在 refusing_pickle 內拒絕。
sys.addaudithook(_refuse_pickle)


@contextmanager
def refusing_pickle() -> Iterator[None]:
    global _refusing_pickle
    _refusing_pickle = True
    try:
        yield
    finally:
        _refusing_pickle = False


def test_every_registered_task_type_has_a_conformance_case() -> None:
    assert sorted(CASES) == sorted(TASK_TYPES)


@pytest.mark.parametrize("task_type", sorted(TASK_TYPES))
def test_every_registered_task_type_has_a_golden_artifact(task_type: str) -> None:
    golden = read_artifact(GOLDEN_DIR / task_type / GOLDEN_FORMAT)

    assert golden.declaration.task_type == task_type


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
    task_type = TASK_TYPES[training.task_type]

    inputs = serving_inputs(reloaded)

    assert inputs.requirements == task_type.serving_requirements(reloaded.declaration)
    assert inputs.requirements == task_type.requirements(training.params)
    declared_weather = reloaded.declaration.inputs.weather
    assert inputs.weather.fields == declared_weather.fields
    assert inputs.weather.aliases == tuple(
        point.alias for point in declared_weather.reference_points
    )


def test_the_task_definition_alone_gives_the_inputs_its_trained_model_declares(
    case: ConformanceCase, artifact: DeclaredModel
) -> None:
    weather = build_weather_spec(
        ["Taipei", "Taichung", "Kaohsiung"],
        [0.5, 0.2, 0.3],
        require_training(case.task).weather.fields,
        DEFAULT_CWA_LOCATIONS,
    )
    weighted = replace_training(case.task, weather=weather)
    declared = platform_artifact(weighted, artifact.model, case.training_data, as_of=TRAINED_AS_OF)

    assert task_serving_inputs(case.task) == serving_inputs(artifact)
    assert task_serving_inputs(weighted) == serving_inputs(declared)
    assert task_serving_inputs(weighted).weather == weather


def _golden_predictions_path(task_type: str) -> Path:
    return GOLDEN_DIR / task_type / f"{GOLDEN_FORMAT}_predictions.json"


def test_the_golden_artifact_predicts_what_it_predicted_when_written(
    case: ConformanceCase,
) -> None:
    task_type = require_training(case.task).task_type
    golden = read_artifact(GOLDEN_DIR / task_type / GOLDEN_FORMAT)
    recorded = json.loads(_golden_predictions_path(task_type).read_text(encoding="utf-8"))

    predictions = golden.predict(case.prediction_data)

    assert golden.declaration.output_contract == case.task.output_contract
    assert predictions.drop(columns="datetime").to_dict("list") == {
        column: pytest.approx(values, rel=1e-9) for column, values in recorded.items()
    }


def test_a_saved_artifact_is_servable(
    case: ConformanceCase, artifact: DeclaredModel, tmp_path: Path
) -> None:
    artifact.save(tmp_path / "artifact")

    report = check_servability(tmp_path / "artifact", case.task)

    assert report.violations == ()


def test_loading_an_artifact_unpickles_nothing(artifact: DeclaredModel, tmp_path: Path) -> None:
    artifact.save(tmp_path / "artifact")

    with refusing_pickle():
        reloaded = read_artifact(tmp_path / "artifact")

    assert reloaded.declaration == artifact.declaration


def test_the_audit_hook_refuses_unpickling_while_loading() -> None:
    pickled = pickle.dumps(OrderedDict(hour=1))

    with refusing_pickle(), pytest.raises(UnpicklingRefusedError):
        pickle.loads(pickled)
    assert pickle.loads(pickled) == OrderedDict(hour=1)
