"""Writing and reading artifacts: what the writer declares, and that serving obeys the declaration."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.tasks.artifact import (
    DeclaredModel,
    HandoffSource,
    UncommittedChangesError,
    platform_artifact,
    read_artifact,
    serving_inputs,
    write_handoff_artifact,
)
from shiro_mlops.tasks.declaration import DECLARATION_FILE, HandoffProvenance, PlatformProvenance
from shiro_mlops.tasks.definition import replace_training, require_training
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import (
    load_model_with_sha256,
    model_directory_sha256,
    save_model,
)
from shiro_mlops.tasks.runner import fit_task
from shiro_mlops.tasks.types.base import PredictionData, TrainingData
from tests.helpers import hourly_load_with_weather

FIXTURES_DIR = Path(__file__).parents[1] / "fixtures"
GOLDEN_V1 = FIXTURES_DIR / "artifacts" / "recursive_regression" / "format_v1"
LAST_HOUR = datetime(2026, 9, 20, 23, 0)
TRAINED_AS_OF = datetime(2026, 9, 21, 0, 5)
FREEZE_SHA256 = "f" * 64
FROZEN_AT = datetime(2026, 9, 21, 1, 0)
STUDY = "lab/2026-09-21-recipe-study"
GOLDEN_PREDICTIONS = [  # MW, recorded when the golden artifact was written
    29999.970163980626,
    30374.29722274095,
    30568.214007417857,
    30926.918456159314,
    31055.987295270643,
    31055.987295270643,
]


def _task():
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    params = require_training(shipped).params
    return replace_training(
        shipped,
        params=params.model_copy(
            update={"model": params.model.model_copy(update={"n_estimators": 20})}
        ),
    )


def _training_data(load: pd.DataFrame | None = None) -> TrainingData:
    hourly, weather = hourly_load_with_weather(24 * 21, LAST_HOUR)
    load = hourly if load is None else load
    return TrainingData(load=load, weather=weather, validation_start=hourly["datetime"].iloc[-48])


def _prediction_data() -> PredictionData:
    load, _ = hourly_load_with_weather(24 * 21, LAST_HOUR)
    future = pd.date_range(LAST_HOUR + pd.Timedelta(hours=1), periods=6, freq="h")
    _, weather = hourly_load_with_weather(6, future[-1].to_pydatetime())
    return PredictionData(
        anchor=pd.Timestamp(LAST_HOUR), load_history=load, weather=weather, horizon_hours=6
    )


@pytest.fixture(scope="module")
def trained_model():
    return fit_task(_task(), _training_data()).model


def test_a_platform_artifact_declares_the_task_the_recipe_and_its_training(trained_model) -> None:
    task = _task()

    declaration = platform_artifact(
        task, trained_model, _training_data(), as_of=TRAINED_AS_OF
    ).declaration

    assert (declaration.format_version, declaration.task_id) == (1, DYNAMIC_HORIZON_FORECAST)
    assert (declaration.output_contract, declaration.task_type) == (
        "load_curve",
        "recursive_regression",
    )
    assert [feature.kind for feature in declaration.features] == [
        "calendar",
        "weather",
        "load_lag",
        "load_rolling",
    ]
    assert declaration.features[2].params == {"hours": [1, 2, 24, 48, 168]}
    assert declaration.inputs.series.model_dump() == {
        "name": "hourly_actual_load",
        "subject": "nationwide",
    }
    assert declaration.inputs.weather.model_dump(mode="json") == {
        "mode": "forecast",
        "fields": ["temperature", "relative_humidity"],
        "reference_points": [{"alias": "Taipei", "weight": 1.0}],
    }
    assert declaration.task_type_params == {}
    assert declaration.max_horizon_hours == 168
    assert declaration.provenance == PlatformProvenance(as_of=TRAINED_AS_OF, commit=None)


def test_the_training_cutoff_is_the_last_fitted_target_hour_holding_actual_load(
    trained_model,
) -> None:
    """Validation hours are held out of fitting, so the gate can score the model on them."""
    hourly, _ = hourly_load_with_weather(24 * 21, LAST_HOUR)
    fitted = hourly.index < len(hourly) - 48
    gap_before_validation = hourly.assign(
        load_mw=hourly["load_mw"].where(~fitted | (hourly.index < len(hourly) - 51))
    )

    declaration = platform_artifact(
        _task(), trained_model, _training_data(gap_before_validation), as_of=TRAINED_AS_OF
    ).declaration

    assert declaration.training_cutoff == LAST_HOUR - pd.Timedelta(hours=51)


def test_without_validation_hours_the_training_cutoff_is_the_last_target_hour(
    trained_model,
) -> None:
    hourly, weather = hourly_load_with_weather(24 * 21, LAST_HOUR)
    everything_fitted = TrainingData(
        load=hourly,
        weather=weather,
        validation_start=pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=1),
    )

    declaration = platform_artifact(
        _task(), trained_model, everything_fitted, as_of=TRAINED_AS_OF
    ).declaration

    assert declaration.training_cutoff == LAST_HOUR


def test_the_declaration_is_written_beside_the_native_model_file(
    trained_model, tmp_path: Path
) -> None:
    directory = tmp_path / "artifact"
    platform_artifact(_task(), trained_model, _training_data(), as_of=TRAINED_AS_OF).save(directory)

    written = json.loads((directory / DECLARATION_FILE).read_text(encoding="utf-8"))

    assert sorted(path.name for path in directory.iterdir()) == [DECLARATION_FILE, "model.txt"]
    assert list(written) == [
        "format_version",
        "task_id",
        "output_contract",
        "task_type",
        "features",
        "inputs",
        "task_type_params",
        "max_horizon_hours",
        "training_cutoff",
        "provenance",
    ]
    assert written["training_cutoff"] == "2026-09-18T23:00:00"
    assert written["provenance"] == {
        "origin": "platform",
        "as_of": "2026-09-21T00:05:00",
        "commit": None,
    }


# --- serving follows the declaration, not [training] ----------------------------------------


def test_serving_follows_the_model_declaration_when_training_params_changed(
    trained_model, tmp_path: Path
) -> None:
    """Editing ``[training.params]`` no longer refuses the model (ModelRecipeMismatchError)."""
    task = _task()
    saved = save_model(
        tmp_path,
        task.task_id,
        platform_artifact(task, trained_model, _training_data(), as_of=TRAINED_AS_OF),
    )
    training = require_training(task)
    edited = replace_training(
        task,
        params=training.params.model_copy(update={"lags": [1], "rolling_windows": [6]}),
        weather=replace(training.weather, fields=("temperature",)),
    )

    loaded = load_model_with_sha256(tmp_path, edited, saved.sha256)

    assert isinstance(loaded.model, DeclaredModel)
    inputs = serving_inputs(loaded.model)
    assert inputs.requirements.lookback_hours == 168
    assert inputs.weather.fields == ("temperature", "relative_humidity")


def test_a_model_directory_without_a_declaration_is_refused_until_retrained(
    trained_model, tmp_path: Path
) -> None:
    """A model saved before the artifact format holds only ``metadata.json`` and ``model.txt``."""
    saved = save_model(
        tmp_path,
        DYNAMIC_HORIZON_FORECAST,
        platform_artifact(_task(), trained_model, _training_data(), as_of=TRAINED_AS_OF),
    )
    (saved.directory / DECLARATION_FILE).rename(saved.directory / "metadata.json")
    sha256 = model_directory_sha256(saved.directory)
    saved.directory.rename(saved.directory.with_name(sha256))

    with pytest.raises(ValueError, match=f"no {DECLARATION_FILE}.*retrain"):
        load_model_with_sha256(tmp_path, _task(), sha256)


def test_a_model_declared_for_another_task_is_refused(trained_model, tmp_path: Path) -> None:
    task = _task()
    other = replace(task, task_id="other_forecast")
    saved = save_model(
        tmp_path,
        task.task_id,
        platform_artifact(other, trained_model, _training_data(), as_of=TRAINED_AS_OF),
    )

    with pytest.raises(ValueError, match="other_forecast"):
        load_model_with_sha256(tmp_path, task, saved.sha256)


# --- the golden artifact of format version 1 ------------------------------------------------


def test_the_golden_format_v1_artifact_loads_and_predicts() -> None:
    golden = read_artifact(GOLDEN_V1)

    predictions = golden.predict(_prediction_data())

    assert golden.declaration.format_version == 1
    assert predictions["predicted_load_mw"].tolist() == pytest.approx(GOLDEN_PREDICTIONS, rel=1e-9)


# --- research hand-off -----------------------------------------------------------------------


def _git(directory: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Lab", "-c", "user.email=lab@example.invalid", *args],
        cwd=directory,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def checkout(tmp_path: Path) -> GitCheckout:
    repository = tmp_path / "repository"
    repository.mkdir()
    _git(repository, "init", "-q")
    (repository / "study.py").write_text("print('study')\n", encoding="utf-8")
    _git(repository, "add", "study.py")
    _git(repository, "commit", "-q", "-m", "study")
    return GitCheckout(repository)


def _hand_off(model, directory: Path, checkout: GitCheckout) -> DeclaredModel:
    task = _task()
    return write_handoff_artifact(
        directory,
        model,
        task=task,
        training_data=_training_data(),
        reference_points=require_training(task).weather.reference_points,
        source=HandoffSource(
            freeze_sha256=FREEZE_SHA256, frozen_at=FROZEN_AT, study_directory=STUDY
        ),
        checkout=checkout,
    )


def test_a_hand_off_records_the_freeze_the_study_and_the_commit(
    trained_model, tmp_path: Path, checkout: GitCheckout
) -> None:
    directory = tmp_path / "handoff"

    _hand_off(trained_model, directory, checkout)

    declaration = read_artifact(directory).declaration
    assert declaration.provenance == HandoffProvenance(
        freeze_sha256=FREEZE_SHA256,
        frozen_at=FROZEN_AT,
        source_revision=checkout.head(),
        study_directory=STUDY,
    )


def test_a_hand_off_is_refused_while_the_worktree_has_uncommitted_changes(
    trained_model, tmp_path: Path, checkout: GitCheckout
) -> None:
    (checkout.directory / "study.py").write_text("print('edited')\n", encoding="utf-8")
    directory = tmp_path / "handoff"

    with pytest.raises(UncommittedChangesError, match="study.py"):
        _hand_off(trained_model, directory, checkout)

    assert not directory.exists()
