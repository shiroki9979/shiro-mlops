"""Storing and deleting model versions through ``ModelVersions`` (docs/reference/ml-tasks.md §4.2).

Storing makes nothing serve, a package that served is never deleted, and presence of the
serving model follows the provenance of its activation. Expected values come from #536
and ADR-0020 §2.6; adoption and retention have their own files.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import ActivationStore, Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.tasks.model_store import SavedModel, model_directory_sha256
from shiro_mlops.tasks.model_versions import (
    ModelVersions,
    ServedHandoffError,
    open_model_versions,
)
from tests.helpers import record_activation, record_verdict, store_named_model

TASK = "sample_task"
NOW = datetime(2026, 12, 1, 0, 0)


@pytest.fixture
def models(sqlite_engine: Engine, tmp_path: Path) -> ModelVersions:
    return open_model_versions(
        sqlite_engine,
        models_root=tmp_path / "models",
        handoffs_root=tmp_path / "handoffs",
        serving_dir=tmp_path / "serving",
    )


class _FileModel:
    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True)
        (directory / "model.txt").write_text("trained", encoding="utf-8")


def _package(tmp_path: Path) -> Path:
    package = tmp_path / "outbox"
    _FileModel().save(package)
    return package


def test_a_stored_platform_model_is_named_by_its_files_and_does_not_serve(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    sha256 = model_directory_sha256(_package(tmp_path))

    saved = models.store_platform_model(TASK, _FileModel())  # type: ignore[arg-type]

    assert saved == SavedModel(tmp_path / "models" / TASK / sha256, sha256)
    assert models.snapshot(TASK).stored == {(Provenance.PLATFORM, sha256)}
    assert ActivationStore(sqlite_engine).history(TASK) == ()


def test_a_hand_off_package_is_copied_into_the_store_of_hand_offs(
    models: ModelVersions, tmp_path: Path
) -> None:
    package = _package(tmp_path)
    sha256 = model_directory_sha256(package)

    saved = models.store_handoff(TASK, package)

    assert saved == SavedModel(tmp_path / "handoffs" / TASK / sha256, sha256)
    assert model_directory_sha256(saved.directory) == sha256
    assert package.is_dir()
    assert models.snapshot(TASK).stored == {(Provenance.HANDOFF, sha256)}


def test_a_hand_off_that_never_served_is_deleted_and_its_records_stay(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    """The same files stored as a platform model are another model version's, and stay."""
    sha256 = store_named_model(tmp_path / "handoffs", TASK, "model")
    assert store_named_model(tmp_path / "models", TASK, "model") == sha256
    record_verdict(sqlite_engine, TASK, sha256, provenance=Provenance.HANDOFF, at=NOW)

    deleted = models.delete_handoff(TASK, sha256)

    assert deleted == tmp_path / "handoffs" / TASK / sha256
    assert models.snapshot(TASK).stored == {(Provenance.PLATFORM, sha256)}
    assert len(GateVerdictStore(sqlite_engine).for_candidate(TASK, sha256)) == 1


def test_a_hand_off_that_served_is_kept_even_after_another_model_replaced_it(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path
) -> None:
    sha256 = store_named_model(tmp_path / "handoffs", TASK, "handoff")
    successor = store_named_model(tmp_path / "models", TASK, "successor")
    record_activation(
        sqlite_engine, TASK, sha256, provenance=Provenance.HANDOFF, basis_record_id=1, at=NOW
    )
    record_activation(sqlite_engine, TASK, successor, basis_record_id=2, at=NOW)

    with pytest.raises(ServedHandoffError, match=f"{sha256} served {TASK}"):
        models.delete_handoff(TASK, sha256)

    assert models.snapshot(TASK).is_stored(sha256, Provenance.HANDOFF)


@pytest.mark.parametrize(("store", "present"), [("handoffs", True), ("models", False)])
def test_the_serving_model_is_looked_for_in_the_store_of_its_provenance(
    models: ModelVersions, sqlite_engine: Engine, tmp_path: Path, store: str, present: bool
) -> None:
    sha256 = store_named_model(tmp_path / store, TASK, "handoff")
    record_activation(
        sqlite_engine, TASK, sha256, provenance=Provenance.HANDOFF, basis_record_id=1, at=NOW
    )

    assert models.serving_model_is_stored(TASK) is present
