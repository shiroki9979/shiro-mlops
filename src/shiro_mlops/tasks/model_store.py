"""Content-addressed platform models: ``<root>/<task_id>/<sha256>/``; task types own the files.

Each model directory is named by the SHA-256 of its files (``model_directory_sha256``),
so a task keeps several models side by side and a stored directory never changes.
Which one serves is not a property of the files: the task's newest activation
(``shiro_mlops.data.activation_store``) names it, and ``ModelStore`` looks it up there.

Only native, non-executable formats are written or read (ADR-0010). A directory holding
``declaration.json`` is an artifact (``src/shiro_mlops/tasks/artifact.py``) and loads as a
``DeclaredModel``. Every directory is hashed before any of its files is parsed, and a
hash other than its name refuses it (ADR-0020 §2.7).

Writers hold the task's lock file ``<root>/.<task_id>.lock`` exclusively, readers
shared; readers open it read-only, so the API can mount ``<root>`` read-only. Adoption
(``ModelStore.adopt_existing``) moves the directory of the earlier one-model-per-task
layout and writes its activation under one exclusive lock, so no reader sees one
without the other.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.sha256 import is_sha256
from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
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
def _shared_lock(root: Path, task_id: str) -> Iterator[None]:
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


def delete_model(root: Path, task_id: str, sha256: str) -> Path:
    """Remove a stored directory under the task's exclusive lock; return where it was.

    Records about it stay; callers decide whether it may go.
    """
    directory = model_directory(root, task_id, sha256)
    with _exclusive_lock(root, task_id):
        if directory.is_dir():
            shutil.rmtree(directory)
    return directory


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
    with _shared_lock(root, task.task_id):
        return _load(root, task, sha256)


def _load(root: Path, task: TaskDefinition, sha256: str) -> LoadedModel:
    directory = model_directory(root, task.task_id, sha256)
    if not directory.is_dir():
        raise ModelNotStoredError(f"No model {sha256} is stored for task {task.task_id!r}")
    actual = model_directory_sha256(directory)
    if actual != sha256:
        raise ModelSha256MismatchError(
            f"Model in {directory} hashes to {actual}, not its name {sha256}; it is not servable"
        )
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
    """The stored platform models of every task and the serving model each activation names.

    ``activations`` is the authority on which model serves; this store only finds its
    directory: under ``root`` for a platform model, under ``handoffs_root`` for a
    hand-off package (``DATA_DIR/handoffs``), by the activation's provenance. A store
    without ``handoffs_root`` cannot find an activated hand-off. ``clock`` stamps the
    activations this store writes (Taiwan-local).
    """

    def __init__(
        self,
        root: Path,
        activations: ActivationStore,
        *,
        handoffs_root: Path | None = None,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        self.root = root
        self.handoffs_root = handoffs_root
        self.activations = activations
        self._clock = clock

    def root_for(self, provenance: Provenance) -> Path:
        """Where models of this provenance are stored, ``<root>/<task_id>/<sha256>/`` under it."""
        if provenance is Provenance.PLATFORM:
            return self.root
        if self.handoffs_root is None:
            raise ModelNotStoredError("This model store has no hand-off root")
        return self.handoffs_root

    def save(self, task_id: str, model: DeclaredModel) -> SavedModel:
        """Store a model beside the task's earlier ones; see ``save_model``."""
        return save_model(self.root, task_id, model)

    def stored_sha256s(
        self, task_id: str, provenance: Provenance = Provenance.PLATFORM
    ) -> tuple[str, ...]:
        """The SHA-256 names of the task's stored models of one provenance, sorted."""
        directory = task_directory(self.root_for(provenance), task_id)
        if not directory.is_dir():
            return ()
        return tuple(
            sorted(
                path.name for path in directory.iterdir() if path.is_dir() and is_sha256(path.name)
            )
        )

    def remove(self, task_id: str, sha256: str) -> None:
        """Delete one stored platform model under the task's exclusive lock; its records stay.

        Only retention (``shiro_mlops.tasks.retention``) calls this, after
        checking the model is neither serving, the platform model nor pinned.
        """
        with _exclusive_lock(self.root, task_id):
            directory = model_directory(self.root, task_id, sha256)
            if directory.is_dir():
                shutil.rmtree(directory)

    def active_sha256(self, task_id: str) -> str | None:
        """The SHA-256 the task's newest activation names; ``None`` before its first."""
        latest = self.activations.latest(task_id)
        return None if latest is None else latest.model_sha256

    def has_active_model(self, task_id: str) -> bool:
        """Whether the newest activation names a directory that is stored; loads nothing."""
        with _shared_lock(self.root, task_id):
            latest = self.activations.latest(task_id)
            if latest is None:
                return False
            try:
                root = self.root_for(latest.activation.provenance)
            except ModelNotStoredError:
                return False
            return model_directory(root, task_id, latest.model_sha256).is_dir()

    def load_active(self, task: TaskDefinition) -> LoadedModel | None:
        """Load the model the task's newest activation names; ``None`` before its first.

        The activation is read under the same shared lock as the platform models, so an
        adoption in progress is waited for. Raises as ``load_model_with_sha256`` does
        when the named directory is missing or does not hash to its name.
        """
        with _shared_lock(self.root, task.task_id):
            latest = self.activations.latest(task.task_id)
            if latest is None:
                return None
            provenance = latest.activation.provenance
            if provenance is Provenance.PLATFORM:
                return _load(self.root, task, latest.model_sha256)
        return load_model_with_sha256(self.root_for(provenance), task, latest.model_sha256)

    def record_activation(
        self,
        task_id: str,
        sha256: str,
        *,
        provenance: Provenance,
        basis: ActivationBasis,
        basis_record_id: int | None = None,
        platform_commit: str | None = None,
    ) -> RecordedActivation:
        """Append an activation stamped with this store's clock; the next load serves ``sha256``.

        Does not check that ``sha256`` is stored: the reconciler
        (``shiro_mlops.tasks.reconciler``), which makes models serve, checks that first.
        """
        return self.activations.append(
            Activation(
                task_id=task_id,
                model_sha256=sha256,
                provenance=provenance,
                basis=basis,
                basis_record_id=basis_record_id,
                platform_commit=platform_commit,
                activated_at=self._clock(),
            )
        )

    def adopt_existing(self, task_id: str) -> RecordedActivation | None:
        """Move a model of the earlier layout, ``<root>/<task_id>/`` itself, under its hash.

        Only an artifact (a directory holding ``declaration.json``) is adopted; a model
        saved before the format stays where it is and the task starts cold. When the
        task has no activation yet, the adopted model gets one: provenance ``platform``,
        basis ``grandfathered``, no platform commit. Returns that activation, or
        ``None`` when nothing was registered.

        The directory is first renamed aside, the activation written, then the
        directory moved into place, all under the task's exclusive lock. A run
        interrupted anywhere finishes on the next call without a second activation.
        """
        current = task_directory(self.root, task_id)
        aside = self.root / f".{task_id}.adopting"
        if not aside.is_dir() and not (current / DECLARATION_FILE).is_file():
            return None
        with _exclusive_lock(self.root, task_id):
            if not aside.is_dir():
                if not (current / DECLARATION_FILE).is_file():
                    return None
                current.rename(aside)
            sha256 = model_directory_sha256(aside)
            registered = None
            if self.activations.latest(task_id) is None:
                registered = self.record_activation(
                    task_id,
                    sha256,
                    provenance=Provenance.PLATFORM,
                    basis=ActivationBasis.GRANDFATHERED,
                )
            target = model_directory(self.root, task_id, sha256)
            target.parent.mkdir(exist_ok=True)
            if target.exists():
                shutil.rmtree(aside)
            else:
                aside.rename(target)
            return registered
