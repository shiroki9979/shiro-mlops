"""Loading a model version by identity (docs/reference/ml-tasks.md §4.2).

The three operations load the serving model, the platform model and a named hand-off
package. All have one strength: stored, servable with the named SHA-256 as the expected
hash, and only then loaded. Expected values come from #535 and ADR-0020 §2.7.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import LoadedModel, model_directory
from shiro_mlops.tasks.model_versions import (
    ModelNotServableError,
    ModelNotStoredError,
    ModelSha256MismatchError,
    ModelVersions,
)
from shiro_mlops.tasks.servability import ServabilityRule
from shiro_mlops.tasks.types.recursive_regression import RecursiveRegression
from tests.helpers import (
    model_versions_in,
    record_activation,
    record_verdict,
    store_golden_artifact,
)

TASK = deployed_task(DYNAMIC_HORIZON_FORECAST)
NOW = datetime(2026, 12, 1, 0, 0)


@pytest.fixture
def models(sqlite_engine: Engine, tmp_path: Path) -> ModelVersions:
    return model_versions_in(sqlite_engine, tmp_path)


def _store(root: Path, **declared: object) -> str:
    return store_golden_artifact(root, TASK.task_id, **declared)


def _serving(engine: Engine, sha256: str, provenance: Provenance) -> RecordedActivation:
    record_id = None if provenance is Provenance.PLATFORM else 1
    return record_activation(
        engine, TASK.task_id, sha256, provenance=provenance, basis_record_id=record_id, at=NOW
    )


def _load_serving(models: ModelVersions, engine: Engine, sha256: str) -> LoadedModel | None:
    """The serving model is a hand-off package here, so it is looked for by its provenance."""
    return models.load_serving(TASK, _serving(engine, sha256, Provenance.HANDOFF))


def _load_platform(models: ModelVersions, engine: Engine, sha256: str) -> LoadedModel | None:
    """The platform model stands by: its verdict names it, and it never served."""
    record_verdict(engine, TASK.task_id, sha256, at=NOW)
    return models.load_platform(TASK, models.snapshot(TASK.task_id))


def _load_handoff(models: ModelVersions, engine: Engine, sha256: str) -> LoadedModel | None:
    return models.load_handoff(TASK, sha256)


Load = Callable[[ModelVersions, Engine, str], LoadedModel | None]

each_operation = pytest.mark.parametrize(
    ("load", "store"),
    [
        pytest.param(_load_serving, "handoffs", id="serving"),
        pytest.param(_load_platform, "models", id="platform"),
        pytest.param(_load_handoff, "handoffs", id="handoff"),
    ],
)


@each_operation
def test_a_stored_servable_model_loads(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path, load: Load, store: str
) -> None:
    _store(tmp_path / store, training_cutoff="2026-09-20T01:00:00")
    sha256 = _store(tmp_path / store, training_cutoff="2026-09-20T02:00:00")

    loaded = load(models, sqlite_engine, sha256)

    assert loaded is not None
    assert loaded.sha256 == sha256
    assert loaded.model.declaration.training_cutoff == datetime(2026, 9, 20, 2, 0)
    assert ServabilityReportStore(sqlite_engine).history(TASK.task_id) == ()


@each_operation
def test_a_model_not_in_the_store_of_its_identity_is_refused(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path, load: Load, store: str
) -> None:
    elsewhere = "models" if store == "handoffs" else "handoffs"
    sha256 = _store(tmp_path / elsewhere)

    with pytest.raises(ModelNotStoredError, match=f"model {sha256} is not stored in .*{store}"):
        load(models, sqlite_engine, sha256)


@each_operation
def test_a_directory_that_does_not_hash_to_the_named_sha256_is_refused(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path, load: Load, store: str
) -> None:
    sha256 = _store(tmp_path / store)
    with (model_directory(tmp_path / store, TASK.task_id, sha256) / "model.txt").open("a") as file:
        file.write("tampered")

    with pytest.raises(ModelSha256MismatchError, match=sha256):
        load(models, sqlite_engine, sha256)


@each_operation
def test_a_model_that_is_not_servable_is_refused_with_the_whole_report(
    models: ModelVersions,
    sqlite_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    load: Load,
    store: str,
) -> None:
    """The files hash to their name and would load; a refused artifact is never handed to its task type."""
    sha256 = _store(tmp_path / store, max_horizon_hours=24)
    parsed: list[Path] = []
    monkeypatch.setattr(
        RecursiveRegression, "load", lambda _self, directory, _declaration: parsed.append(directory)
    )

    with pytest.raises(ModelNotServableError) as refused:
        load(models, sqlite_engine, sha256)

    assert refused.value.report.rules == (ServabilityRule.HORIZON_TOO_SHORT,)
    assert sha256 in str(refused.value)
    assert refused.value.report.to_text() in str(refused.value)
    assert parsed == []
    assert ServabilityReportStore(sqlite_engine).history(TASK.task_id) == ()


def test_the_serving_model_comes_with_the_activation_that_names_it(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    earlier = _store(tmp_path / "models", training_cutoff="2026-09-20T01:00:00")
    _serving(sqlite_engine, earlier, Provenance.PLATFORM)
    activation = _serving(sqlite_engine, _store(tmp_path / "handoffs"), Provenance.HANDOFF)

    named = models.serving_activation(TASK.task_id)
    assert named == models.snapshot(TASK.task_id).serving == activation
    loaded = models.load_serving(TASK, named)

    assert loaded.activation == activation
    assert loaded.sha256 == activation.model_sha256


def test_the_model_loaded_is_the_one_the_snapshot_names_not_a_newer_one(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    old = _store(tmp_path / "models", training_cutoff="2026-09-20T01:00:00")
    _serving(sqlite_engine, old, Provenance.PLATFORM)
    versions = models.snapshot(TASK.task_id)
    new = _store(tmp_path / "models", training_cutoff="2026-09-20T02:00:00")
    record_verdict(sqlite_engine, TASK.task_id, new, old, at=NOW)
    _serving(sqlite_engine, new, Provenance.PLATFORM)

    assert versions.serving is not None
    serving = models.load_serving(TASK, versions.serving)
    platform = models.load_platform(TASK, versions)

    assert platform is not None
    assert (serving.sha256, platform.sha256) == (old, old)


def test_a_task_without_a_serving_or_a_platform_model_has_nothing_to_load(
    models: ModelVersions, tmp_path: Path
) -> None:
    _store(tmp_path / "models")
    versions = models.snapshot(TASK.task_id)

    assert versions.serving is None
    assert models.serving_activation(TASK.task_id) is None
    assert models.load_platform(TASK, versions) is None


def test_the_model_versions_of_another_task_are_not_loaded(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    """Its artifact would be looked for in the wrong task's store; the caller mixed two tasks up."""
    sha256 = _store(tmp_path / "models")
    activation = _serving(sqlite_engine, sha256, Provenance.PLATFORM)
    versions = models.snapshot(TASK.task_id)
    other = replace(TASK, task_id="other_forecast")

    with pytest.raises(ValueError, match=f"{TASK.task_id}.*other_forecast"):
        models.load_serving(other, activation)
    with pytest.raises(ValueError, match=f"{TASK.task_id}.*other_forecast"):
        models.load_platform(other, versions)


def _loaded_sha256(models: ModelVersions) -> str | None:
    serving = models.serving_activation(TASK.task_id)
    return None if serving is None else models.load_serving(TASK, serving).sha256


def _is_stored(models: ModelVersions) -> bool:
    return models.serving_model_is_stored(TASK.task_id)


def _snapshot_has_it_stored(models: ModelVersions) -> bool:
    versions = models.snapshot(TASK.task_id)
    serving = versions.serving
    return serving is not None and versions.is_stored(
        serving.model_sha256, serving.activation.provenance
    )


@pytest.mark.parametrize("read", [_loaded_sha256, _is_stored, _snapshot_has_it_stored])
def test_a_reader_waits_for_an_adoption_and_then_finds_the_adopted_model(
    models: ModelVersions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[ModelVersions], str | bool | None],
) -> None:
    """The activation is written before the files are in place; both happen under the task's lock."""
    root = tmp_path / "models"
    sha256 = _store(root)
    earlier_layout = tmp_path / "earlier"
    model_directory(root, TASK.task_id, sha256).rename(earlier_layout)
    shutil.rmtree(root / TASK.task_id)
    earlier_layout.rename(root / TASK.task_id)
    real_rename = Path.rename

    with ThreadPoolExecutor(max_workers=1) as executor:
        readers = []

        def read_during_the_move(self: Path, target: Path) -> Path:
            if Path(target).name == sha256 and not readers:
                readers.append(executor.submit(read, models))
                with pytest.raises(FutureTimeoutError):
                    readers[0].result(timeout=0.5)
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", read_during_the_move)
        models.adopt_existing(TASK.task_id)
        found = readers[0].result()

    assert found == (sha256 if read is _loaded_sha256 else True)
