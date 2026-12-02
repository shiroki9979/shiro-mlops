"""Content-addressed model directories, their hashes, and the serving model the activation log names."""

import builtins
import errno
import io
import os
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
)
from shiro_mlops.tasks import model_store
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.model_store import (
    ModelNotStoredError,
    ModelSha256MismatchError,
    ModelStore,
    load_model_with_sha256,
    model_directory,
    model_directory_sha256,
    save_model,
)

_TASK_ID = "sample_task"
_TASK = SimpleNamespace(task_id=_TASK_ID)
_NOW = datetime(2026, 12, 2, 9, 30)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    models = tmp_path / "models"
    models.mkdir()
    return models


@pytest.fixture
def activations(sqlite_engine: Engine) -> ActivationStore:
    return ActivationStore(sqlite_engine)


@pytest.fixture
def store(root: Path, activations: ActivationStore) -> ModelStore:
    return ModelStore(root, activations, clock=lambda: _NOW)


class _RecordingModel:
    """A task model double whose saved files reveal which version was written."""

    def __init__(self, version: str, fail: bool = False):
        self.version = version
        self.fail = fail
        self.declaration = SimpleNamespace(task_id=_TASK_ID)

    def predict(self, data) -> pd.DataFrame:  # pragma: no cover - never called
        raise NotImplementedError

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True)
        (directory / "version.txt").write_text(self.version, encoding="utf-8")
        (directory / DECLARATION_FILE).write_text("{}", encoding="utf-8")
        if self.fail:
            raise OSError("disk full")


def _stub_recording_task_type(
    monkeypatch: pytest.MonkeyPatch, on_load: Callable[[], None] = lambda: None
) -> None:
    def read_artifact(directory: Path) -> _RecordingModel:
        model = _RecordingModel((directory / "version.txt").read_text(encoding="utf-8"))
        on_load()
        return model

    monkeypatch.setattr(model_store, "read_artifact", read_artifact)


def _hash_of(tmp_path: Path, version: str) -> str:
    """The hash an independently written copy of one recorded version has."""
    directory = tmp_path / "reference" / version
    _RecordingModel(version).save(directory)
    return model_directory_sha256(directory)


def _activate(activations: ActivationStore, sha256: str) -> None:
    activations.append(
        Activation(
            task_id=_TASK_ID,
            model_sha256=sha256,
            provenance=Provenance.PLATFORM,
            basis=ActivationBasis.GRANDFATHERED,
            basis_record_id=None,
            platform_commit=None,
            activated_at=_NOW,
        )
    )


def _task_entries(root: Path) -> list[str]:
    return sorted(path.name for path in (root / _TASK_ID).iterdir())


def _root_directories(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir() if path.is_dir())


# --- Content-addressed storage -------------------------------------------------------------


def test_a_model_is_stored_under_the_hash_of_its_files(root: Path, tmp_path: Path) -> None:
    saved = save_model(root, _TASK_ID, _RecordingModel("v1"))

    assert saved.sha256 == _hash_of(tmp_path, "v1")
    assert saved.directory == model_directory(root, _TASK_ID, saved.sha256)
    assert saved.directory == root / _TASK_ID / saved.sha256
    assert model_directory_sha256(saved.directory) == saved.directory.name


def test_saving_another_model_keeps_the_earlier_one(root: Path) -> None:
    first = save_model(root, _TASK_ID, _RecordingModel("v1"))
    second = save_model(root, _TASK_ID, _RecordingModel("v2"))

    assert _task_entries(root) == sorted([first.sha256, second.sha256])
    assert (first.directory / "version.txt").read_text(encoding="utf-8") == "v1"
    assert _root_directories(root) == [_TASK_ID]


def test_saving_the_same_files_again_keeps_one_copy(root: Path) -> None:
    first = save_model(root, _TASK_ID, _RecordingModel("v1"))

    again = save_model(root, _TASK_ID, _RecordingModel("v1"))

    assert again == first
    assert _task_entries(root) == [first.sha256]
    assert _root_directories(root) == [_TASK_ID]


def test_a_failed_save_leaves_only_the_earlier_models(root: Path) -> None:
    first = save_model(root, _TASK_ID, _RecordingModel("v1"))

    with pytest.raises(OSError, match="disk full"):
        save_model(root, _TASK_ID, _RecordingModel("v2", fail=True))

    assert _task_entries(root) == [first.sha256]
    assert _root_directories(root) == [_TASK_ID]


def test_loading_returns_the_model_stored_under_that_hash(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = save_model(root, _TASK_ID, _RecordingModel("v1"))
    save_model(root, _TASK_ID, _RecordingModel("v2"))
    _stub_recording_task_type(monkeypatch)

    loaded = load_model_with_sha256(root, _TASK, first.sha256)

    assert (loaded.model.version, loaded.sha256) == ("v1", first.sha256)


def test_a_hash_not_stored_for_the_task_is_refused(root: Path, tmp_path: Path) -> None:
    with pytest.raises(ModelNotStoredError):
        load_model_with_sha256(root, _TASK, _hash_of(tmp_path, "v1"))


def test_a_directory_whose_files_no_longer_match_its_name_is_refused_before_parsing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = save_model(root, _TASK_ID, _RecordingModel("v1"))
    (saved.directory / "version.txt").write_text("tampered", encoding="utf-8")
    parsed: list[str] = []
    _stub_recording_task_type(monkeypatch, on_load=lambda: parsed.append("parsed"))

    with pytest.raises(ModelSha256MismatchError, match="not servable"):
        load_model_with_sha256(root, _TASK, saved.sha256)

    assert parsed == []


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _mount_read_only(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Refuse every write or create under ``root`` as a read-only mount does, even for root users."""

    def refuse(path) -> None:
        if Path(path).is_relative_to(root):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(path))

    real_os_open, real_io_open = os.open, io.open

    def os_open(path, flags, *args, **kwargs):
        if flags & _WRITE_FLAGS:
            refuse(path)
        return real_os_open(path, flags, *args, **kwargs)

    def io_open(file, mode="r", *args, **kwargs):
        if isinstance(file, str | os.PathLike) and set(mode) & set("wax+"):
            refuse(file)
        return real_io_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(io, "open", io_open)
    monkeypatch.setattr(builtins, "open", io_open)


def test_a_stored_model_loads_from_a_read_only_model_root(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API mounts the models read-only; a shared lock must not need write access (#204)."""
    saved = save_model(root, _TASK_ID, _RecordingModel("v1"))
    _stub_recording_task_type(monkeypatch)
    _mount_read_only(monkeypatch, root)

    loaded = load_model_with_sha256(root, _TASK, saved.sha256)

    assert (loaded.model.version, loaded.sha256) == ("v1", saved.sha256)


def test_a_task_without_activations_serves_no_model_from_a_read_only_root(
    store: ModelStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task never trained has no lock file either; a reader must not try to create one."""
    _mount_read_only(monkeypatch, root)

    assert store.load_active(_TASK) is None
    assert not store.has_active_model(_TASK_ID)


# --- The serving model is the one the newest activation names ------------------------------


def test_the_serving_model_is_the_newest_activation_even_beside_newer_files(
    store: ModelStore, activations: ActivationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = store.save(_TASK_ID, _RecordingModel("v1"))
    _activate(activations, first.sha256)
    store.save(_TASK_ID, _RecordingModel("v2"))
    _stub_recording_task_type(monkeypatch)

    loaded = store.load_active(_TASK)

    assert loaded is not None
    assert (loaded.model.version, loaded.sha256) == ("v1", first.sha256)
    assert store.active_sha256(_TASK_ID) == first.sha256
    assert store.has_active_model(_TASK_ID)


def test_stored_files_without_an_activation_serve_nothing(store: ModelStore) -> None:
    store.save(_TASK_ID, _RecordingModel("v1"))

    assert store.active_sha256(_TASK_ID) is None
    assert store.load_active(_TASK) is None
    assert not store.has_active_model(_TASK_ID)


def test_an_activation_whose_directory_is_gone_has_no_model(
    store: ModelStore, activations: ActivationStore
) -> None:
    saved = store.save(_TASK_ID, _RecordingModel("v1"))
    _activate(activations, saved.sha256)
    shutil.rmtree(saved.directory)

    assert not store.has_active_model(_TASK_ID)
    with pytest.raises(ModelNotStoredError):
        store.load_active(_TASK)


# --- Adopting the model directory of the earlier layout ------------------------------------


def _legacy_install(root: Path, version: str, *, declared: bool = True) -> str:
    """Write a model where the earlier layout kept it, ``root/<task_id>/``, and return its hash."""
    directory = root / _TASK_ID
    _RecordingModel(version).save(directory)
    if not declared:
        (directory / DECLARATION_FILE).unlink()
    (root / f".{_TASK_ID}.lock").touch()
    return model_directory_sha256(directory)


def test_an_existing_artifact_is_moved_under_its_hash_and_grandfathered(
    store: ModelStore, root: Path, activations: ActivationStore
) -> None:
    sha256 = _legacy_install(root, "v1")

    adopted = store.adopt_existing(_TASK_ID)

    assert adopted is not None
    assert _task_entries(root) == [sha256]
    assert model_directory_sha256(root / _TASK_ID / sha256) == sha256
    assert activations.history(_TASK_ID) == (adopted,)
    assert adopted.activation == Activation(
        task_id=_TASK_ID,
        model_sha256=sha256,
        provenance=Provenance.PLATFORM,
        basis=ActivationBasis.GRANDFATHERED,
        basis_record_id=None,
        platform_commit=None,
        activated_at=_NOW,
    )
    assert store.active_sha256(_TASK_ID) == sha256


def test_adopting_again_registers_nothing_more(
    store: ModelStore, root: Path, activations: ActivationStore
) -> None:
    sha256 = _legacy_install(root, "v1")
    store.adopt_existing(_TASK_ID)

    assert store.adopt_existing(_TASK_ID) is None

    assert len(activations.history(_TASK_ID)) == 1
    assert _task_entries(root) == [sha256]


def test_a_model_saved_before_the_artifact_format_is_neither_moved_nor_registered(
    store: ModelStore, root: Path, activations: ActivationStore
) -> None:
    _legacy_install(root, "v1", declared=False)

    assert store.adopt_existing(_TASK_ID) is None

    assert activations.history(_TASK_ID) == ()
    assert _task_entries(root) == ["version.txt"]
    assert not store.has_active_model(_TASK_ID)


def test_a_task_without_a_model_has_nothing_to_adopt(
    store: ModelStore, activations: ActivationStore
) -> None:
    assert store.adopt_existing(_TASK_ID) is None
    assert activations.history(_TASK_ID) == ()


def test_an_adoption_interrupted_after_registering_finishes_without_a_second_row(
    store: ModelStore, root: Path, activations: ActivationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha256 = _legacy_install(root, "v1")
    real_rename = Path.rename

    def crash_on_the_final_move(self: Path, target: Path) -> Path:
        if Path(target).name == sha256:
            raise OSError("crashed")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", crash_on_the_final_move)
    with pytest.raises(OSError, match="crashed"):
        store.adopt_existing(_TASK_ID)
    monkeypatch.setattr(Path, "rename", real_rename)

    assert store.adopt_existing(_TASK_ID) is None

    assert [row.model_sha256 for row in activations.history(_TASK_ID)] == [sha256]
    assert _task_entries(root) == [sha256]
    assert store.has_active_model(_TASK_ID)


def test_a_reader_waits_for_an_adoption_and_then_loads_the_adopted_model(
    store: ModelStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registering and moving share one exclusive lock, so no reader sees one without the other."""
    sha256 = _legacy_install(root, "v1")
    _stub_recording_task_type(monkeypatch)
    real_rename = Path.rename

    with ThreadPoolExecutor(max_workers=1) as executor:
        readers = []

        def read_during_the_move(self: Path, target: Path) -> Path:
            if Path(target).name == sha256 and not readers:
                reader = executor.submit(store.load_active, _TASK)
                readers.append(reader)
                with pytest.raises(FutureTimeoutError):
                    reader.result(timeout=0.2)
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", read_during_the_move)
        store.adopt_existing(_TASK_ID)
        loaded = readers[0].result()

    assert loaded is not None
    assert (loaded.model.version, loaded.sha256) == ("v1", sha256)


# --- Directory hash ------------------------------------------------------------------------


def _write_files(directory: Path, files: dict[str, bytes]) -> Path:
    for relative, content in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return directory


_MODEL_FILES = {"model.txt": b"booster", "params/task.json": b'{"lags": [1, 24]}'}


def test_model_hash_is_the_full_sha256_hex_digest(tmp_path: Path) -> None:
    digest = model_directory_sha256(_write_files(tmp_path / "model", _MODEL_FILES))

    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")


def test_same_model_files_give_the_same_hash_wherever_and_in_whatever_order_they_were_written(
    tmp_path: Path,
) -> None:
    first = _write_files(tmp_path / "first", _MODEL_FILES)
    second = _write_files(tmp_path / "second", dict(reversed(list(_MODEL_FILES.items()))))

    assert model_directory_sha256(first) == model_directory_sha256(second)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"model.txt": b"booster v2"}, id="content-changed"),
        pytest.param({"extra.json": b"{}"}, id="file-added"),
    ],
)
def test_changing_or_adding_a_file_changes_the_hash(
    tmp_path: Path, change: dict[str, bytes]
) -> None:
    directory = _write_files(tmp_path / "model", _MODEL_FILES)
    before = model_directory_sha256(directory)

    _write_files(directory, change)

    assert model_directory_sha256(directory) != before


def test_moving_content_to_another_file_name_changes_the_hash(tmp_path: Path) -> None:
    original = _write_files(tmp_path / "original", {"a.txt": b"same"})
    renamed = _write_files(tmp_path / "renamed", {"b.txt": b"same"})

    assert model_directory_sha256(original) != model_directory_sha256(renamed)


def test_file_timestamps_do_not_change_the_hash(tmp_path: Path) -> None:
    directory = _write_files(tmp_path / "model", _MODEL_FILES)
    before = model_directory_sha256(directory)

    for path in directory.rglob("*"):
        os.utime(path, (0, 0))

    assert model_directory_sha256(directory) == before
