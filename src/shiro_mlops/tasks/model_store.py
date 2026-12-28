"""Content-addressed model directories: ``<root>/<task_id>/<sha256>/``; task types own the files.

Each model directory is named by the SHA-256 of its files (``model_directory_sha256``),
so a task keeps several models side by side and a stored directory never changes.
Which one serves is not a property of the files: the task's newest activation
(``shiro_mlops.data.activation_store``) names it. Platform code reaches the directories
through ``shiro_mlops.tasks.model_versions.ModelVersions``, which knows both;
``ModelStore`` is its internal half that only handles files.

Only native, non-executable formats are written or read (ADR-0010). A directory holding
``declaration.json`` is an artifact (``src/shiro_mlops/tasks/artifact.py``) and loads as a
``DeclaredModel``. Every directory is hashed before any of its files is parsed, and a
hash other than its name refuses it (ADR-0020 §2.7).

Writers hold the task's lock file ``<root>/.<task_id>.lock`` exclusively, readers
shared; readers open it read-only, so the API can mount ``<root>`` read-only. Adoption
(``ModelStore.adopt``) moves the directory of the earlier one-model-per-task layout and
registers it under one exclusive lock, so no reader sees one without the other.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from shiro_mlops.core.sha256 import is_sha256
from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.tasks.artifact import DeclaredModel, read_artifact
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.definition import TaskDefinition


def task_directory(root: Path, task_id: str) -> Path:
    """The directory holding every stored model of one task."""
    return root / task_id


def model_directory(root: Path, task_id: str, sha256: str) -> Path:
    """The directory of one stored model, named by the hash of its files."""
    return task_directory(root, task_id) / sha256


def model_directory_sha256(directory: Path) -> str:
    """Identify a model version by its files alone, independent of MLflow.

    Files are visited in order of their relative POSIX path; each contributes its
    UTF-8 path, a NUL byte, its size as 8-byte big-endian and its content. Timestamps
    and listing order therefore never change the 64-character hex digest.
    """
    files = sorted(
        (path.relative_to(directory).as_posix(), path)
        for path in directory.rglob("*")
        if path.is_file()
    )
    digest = hashlib.sha256()
    for relative, path in files:
        content = path.read_bytes()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


class UndeclaredModelError(ValueError):
    """The model directory has no ``declaration.json``: it predates the artifact format."""


class ArtifactTaskMismatchError(ValueError):
    """The artifact in a task's model directory declares another ML task."""


class ModelSha256MismatchError(ValueError):
    """The model directory's hash is not its name, so its files are not parsed."""

    def __init__(self, directory: Path, *, actual: str, expected: str) -> None:
        super().__init__(
            f"Model in {directory} hashes to {actual}, not its name {expected}; it is not servable"
        )
        self.actual = actual
        self.expected = expected


class ModelNotStoredError(LookupError):
    """No directory of the task is named by the requested SHA-256."""


def _lock_path(root: Path, task_id: str) -> Path:
    return root / f".{task_id}.lock"


@contextmanager
def _holding(descriptor: int, operation: int) -> Iterator[None]:
    try:
        fcntl.flock(descriptor, operation)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _exclusive_lock(root: Path, task_id: str) -> Iterator[None]:
    """Serialize writers of one task's directory with its readers, across processes."""
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(_lock_path(root, task_id), os.O_RDWR | os.O_CREAT, 0o666)
    with _holding(descriptor, fcntl.LOCK_EX):
        yield


@contextmanager
def shared_lock(root: Path, task_id: str) -> Iterator[None]:
    """Hold the task's lock as a reader; holds nothing when no writer ever created the lock file.

    The lock file is opened read-only, since ``LOCK_SH`` needs no write access and the
    API mounts the models read-only. Without a lock file the store never wrote or moved
    anything for the task, so there is nothing to wait for.
    """
    try:
        descriptor = os.open(_lock_path(root, task_id), os.O_RDONLY)
    except FileNotFoundError:
        yield
        return
    with _holding(descriptor, fcntl.LOCK_SH):
        yield


@dataclass(frozen=True)
class SavedModel:
    """Where a model was stored and the hash of its files, which is also the directory's name."""

    directory: Path
    sha256: str


@dataclass(frozen=True)
class LoadedModel:
    """A loaded model paired with the hash of the directory it was read from."""

    model: DeclaredModel
    sha256: str


def save_model(root: Path, task_id: str, model: DeclaredModel) -> SavedModel:
    """Write the model into staging, hash it, and move it to ``<root>/<task_id>/<sha256>/``.

    Earlier models stay. Saving files already stored keeps the stored copy. A reader
    never sees a half-written directory: the move is one rename of a complete one.
    Storing a model does not make it serve; an activation does.
    """
    return _store_staged(root, task_id, model.save)


def store_directory(root: Path, task_id: str, source: Path) -> SavedModel:
    """Copy an artifact directory to ``<root>/<task_id>/<sha256>/``, hashing the copy, as ``save_model`` does."""
    return _store_staged(root, task_id, lambda staging: shutil.copytree(source, staging))


def _store_staged(root: Path, task_id: str, write: Callable[[Path], object]) -> SavedModel:
    root.mkdir(parents=True, exist_ok=True)
    staging = root / f".{task_id}.staging-{uuid.uuid4().hex}"
    try:
        write(staging)
        sha256 = model_directory_sha256(staging)
        target = model_directory(root, task_id, sha256)
        with _exclusive_lock(root, task_id):
            if not target.exists():
                target.parent.mkdir(exist_ok=True)
                staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return SavedModel(directory=target, sha256=sha256)


def load_model_with_sha256(root: Path, task: TaskDefinition, sha256: str) -> LoadedModel:
    """Hash the task's directory named ``sha256``, then load it, under one shared lock.

    Raises ``ModelNotStoredError`` when no such directory exists and
    ``ModelSha256MismatchError``, before any file is parsed, when its files no longer
    hash to its name.
    """
    with shared_lock(root, task.task_id):
        return _load(root, task, sha256)


def verified_directory(root: Path, task_id: str, sha256: str) -> Path:
    """The task's directory named ``sha256``, once its files hash to that name; parses none of them.

    Hold ``shared_lock`` until done with the files. Raises ``ModelNotStoredError`` when no
    such directory exists and ``ModelSha256MismatchError`` when its files hash otherwise.
    """
    directory = model_directory(root, task_id, sha256)
    if not directory.is_dir():
        raise ModelNotStoredError(f"model {sha256} is not stored in {directory.parent}")
    actual = model_directory_sha256(directory)
    if actual != sha256:
        raise ModelSha256MismatchError(directory, actual=actual, expected=sha256)
    return directory


def _load(root: Path, task: TaskDefinition, sha256: str) -> LoadedModel:
    directory = verified_directory(root, task.task_id, sha256)
    return LoadedModel(model=_read_model(directory, task), sha256=sha256)


def _read_model(directory: Path, task: TaskDefinition) -> DeclaredModel:
    """An artifact loads by its declaration, which must name the task loading it."""
    if not (directory / DECLARATION_FILE).is_file():
        raise UndeclaredModelError(
            f"Model in {directory} has no {DECLARATION_FILE}: it predates the artifact format; "
            "retrain the task to replace it"
        )
    declared = read_artifact(directory)
    if declared.declaration.task_id != task.task_id:
        raise ArtifactTaskMismatchError(
            f"Model in {directory} is declared for task "
            f"{declared.declaration.task_id!r}, not {task.task_id!r}"
        )
    return declared


class ModelStore:
    """The stored model directories of every task: platform models under one root, hand-offs under another.

    Internal to ``shiro_mlops.tasks.model_versions.ModelVersions``: no other module builds
    or names it, and callers get neither root. It knows files only; whether a model may be
    deleted, and which one serves, is decided from the records there.
    """

    def __init__(self, *, models_root: Path, handoffs_root: Path) -> None:
        self._roots = {Provenance.PLATFORM: models_root, Provenance.HANDOFF: handoffs_root}

    def task_directory(self, task_id: str, provenance: Provenance) -> Path:
        """The directory holding the task's stored models of one provenance."""
        return task_directory(self._roots[provenance], task_id)

    def directory(self, task_id: str, sha256: str, provenance: Provenance) -> Path:
        """Where one model is stored, whether or not it is there."""
        return model_directory(self._roots[provenance], task_id, sha256)

    def save(self, task_id: str, model: DeclaredModel) -> SavedModel:
        """Store a platform model beside the task's earlier ones; see ``save_model``."""
        return save_model(self._roots[Provenance.PLATFORM], task_id, model)

    def copy_handoff(self, task_id: str, source: Path) -> SavedModel:
        """Store a copy of a hand-off package; see ``store_directory``."""
        return store_directory(self._roots[Provenance.HANDOFF], task_id, source)

    def stored_sha256s(self, task_id: str, provenance: Provenance) -> tuple[str, ...]:
        """The SHA-256 names of the task's stored models of one provenance, sorted."""
        directory = self.task_directory(task_id, provenance)
        if not directory.is_dir():
            return ()
        return tuple(
            sorted(
                path.name for path in directory.iterdir() if path.is_dir() and is_sha256(path.name)
            )
        )

    def delete(self, task_id: str, sha256: str, provenance: Provenance) -> Path:
        """Remove a stored directory under the task's exclusive lock; return where it was."""
        directory = self.directory(task_id, sha256, provenance)
        with _exclusive_lock(self._roots[provenance], task_id):
            if directory.is_dir():
                shutil.rmtree(directory)
        return directory

    def reading(self, task_id: str, provenance: Provenance) -> AbstractContextManager[None]:
        """Hold the task's lock as a reader; see ``shared_lock``."""
        return shared_lock(self._roots[provenance], task_id)

    def verified_directory(self, task_id: str, sha256: str, provenance: Provenance) -> Path:
        """The directory of one stored model once its files hash to its name; see ``verified_directory``."""
        return verified_directory(self._roots[provenance], task_id, sha256)

    def adopt(
        self, task_id: str, register: Callable[[str], RecordedActivation | None]
    ) -> RecordedActivation | None:
        """Move a model of the earlier layout, ``<root>/<task_id>/`` itself, under its hash.

        Only an artifact (a directory holding ``declaration.json``) is adopted. Returns what
        ``register``, called with the model's SHA-256, returned; ``None`` when there was
        nothing to adopt.

        The directory is first renamed aside, ``register`` called, then the directory
        moved into place, all under the task's exclusive lock. A run interrupted anywhere
        finishes on the next call, which calls ``register`` again.
        """
        root = self._roots[Provenance.PLATFORM]
        current = task_directory(root, task_id)
        aside = root / f".{task_id}.adopting"
        if not aside.is_dir() and not (current / DECLARATION_FILE).is_file():
            return None
        with _exclusive_lock(root, task_id):
            if not aside.is_dir():
                if not (current / DECLARATION_FILE).is_file():
                    return None
                current.rename(aside)
            sha256 = model_directory_sha256(aside)
            registered = register(sha256)
            target = model_directory(root, task_id, sha256)
            target.parent.mkdir(exist_ok=True)
            if target.exists():
                shutil.rmtree(aside)
            else:
                aside.rename(target)
            return registered
