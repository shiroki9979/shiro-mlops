"""Per-task model directories: the platform assigns ``<root>/<task_id>``; task types own the files.

Only native, non-executable formats are written or read (ADR-0010). A directory
holding ``declaration.json`` is an artifact (``tasks/artifact.py``) and loads as a
``DeclaredModel``; a task type that writes artifacts refuses a directory without one,
so a model saved before the format serves nothing until retrained. A legacy
``model.joblib`` is never loaded; a task without a model directory is simply
untrained until its next training run.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import os
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from shiro_mlops.tasks.artifact import read_artifact
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.definition import TaskDefinition, require_training
from shiro_mlops.tasks.types import DECLARED_TASK_TYPES, get_task_type
from shiro_mlops.tasks.types.base import LegacyTaskType, TaskModel

_AT_FDCWD = -100
_RENAME_EXCHANGE = 2
# 核心沒有 renameat2（如 macOS）或檔案系統不支援 RENAME_EXCHANGE 時改以 rename 模擬交換。
_EXCHANGE_UNSUPPORTED = frozenset({errno.ENOSYS, errno.EINVAL})


def model_directory(root: Path, task_id: str) -> Path:
    """The directory holding the current model of one task."""
    return root / task_id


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
    """The task type writes artifacts, but the model directory has no ``declaration.json``."""


class ArtifactTaskMismatchError(ValueError):
    """The artifact in a task's model directory declares another ML task."""


class ModelSha256MismatchError(ValueError):
    """The model directory's hash is not the one expected, so its files are not parsed."""


class MissingModelLockError(RuntimeError):
    """A model directory has no lock file, so the model store never installed it."""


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
    """Serialize a model directory swap with readers across service and training processes."""
    descriptor = os.open(_lock_path(root, task_id), os.O_RDWR | os.O_CREAT, 0o666)
    with _holding(descriptor, fcntl.LOCK_EX):
        yield


@contextmanager
def _shared_lock(root: Path, task_id: str) -> Iterator[bool]:
    """Hold the task's lock as a reader; yields ``False``, holding nothing, when it is untrained."""
    descriptor = _open_lock_for_reading(root, task_id)
    if descriptor is None:
        yield False
        return
    with _holding(descriptor, fcntl.LOCK_SH):
        yield True


def _open_lock_for_reading(root: Path, task_id: str) -> int | None:
    """Open the lock read-only, since ``LOCK_SH`` needs no write access and the API mounts the models read-only.

    Only a writer creates the lock file, before installing the first model, so a
    missing lock file beside a missing model directory means the task is untrained.
    A directory found after the lock was missing may be a first training finishing
    meanwhile, so the lock is looked for once more before the directory is rejected.
    """
    path = _lock_path(root, task_id)
    try:
        return os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        if not model_directory(root, task_id).exists():
            return None
    try:
        return os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        raise MissingModelLockError(
            f"{model_directory(root, task_id)} has no {path.name}, so the model store did not"
            " install it; retrain the task to replace it."
        ) from None


def _exchange_directories(staging: Path, target: Path) -> None:
    """Atomically exchange two non-empty directories on Linux."""
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "Atomic directory exchange is unavailable")
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    if (
        renameat2(_AT_FDCWD, os.fsencode(staging), _AT_FDCWD, os.fsencode(target), _RENAME_EXCHANGE)
        != 0
    ):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), f"{staging} <-> {target}")


def _previous_directory(target: Path) -> Path:
    return target.with_name(f".{target.name}.previous")


def _swap_by_renames(staging: Path, target: Path) -> None:
    """Emulate the exchange with renames; readers wait on the lock, so only a crash sees the gap.

    A crash between the renames leaves the task without a model until its next
    training, which clears the stranded old directory before installing.
    """
    previous = _previous_directory(target)
    target.rename(previous)
    try:
        staging.rename(target)
    except OSError:
        previous.rename(target)
        raise
    previous.rename(staging)


def _clear_previous_left_by_a_crash(target: Path) -> None:
    """A crash inside ``_swap_by_renames`` strands the old model; nothing else removes it."""
    previous = _previous_directory(target)
    if previous.exists():
        shutil.rmtree(previous)


def _install(staging: Path, target: Path) -> None:
    """Leave the new model at ``target`` and any previous model at ``staging``.

    Runs under the task's exclusive lock, so clearing a stranded old model races no reader.
    """
    _clear_previous_left_by_a_crash(target)
    if not target.exists():
        staging.rename(target)
        return
    try:
        _exchange_directories(staging, target)
    except OSError as error:
        if error.errno not in _EXCHANGE_UNSUPPORTED:
            raise
        _swap_by_renames(staging, target)


@dataclass(frozen=True)
class SavedModel:
    """Where a model was installed and the hash of the files installed there."""

    directory: Path
    sha256: str


@dataclass(frozen=True)
class LoadedModel:
    """A loaded model paired with the hash of the very directory version it was read from."""

    model: TaskModel
    sha256: str


def save_model(root: Path, task_id: str, model: TaskModel) -> SavedModel:
    """Write the model into staging, then install it under the task's exclusive lock.

    Readers never observe a half-written or missing model. On Linux the swap is
    one atomic exchange; elsewhere it falls back to renames. A per-task lock keeps
    readers on one version while the old directory is removed after the swap.
    The hash is taken from staging, whose files are exactly the ones installed.
    """
    root.mkdir(parents=True, exist_ok=True)
    target = model_directory(root, task_id)
    token = uuid.uuid4().hex
    staging = root / f".{task_id}.staging-{token}"
    try:
        model.save(staging)
        sha256 = model_directory_sha256(staging)
        with _exclusive_lock(root, task_id):
            _install(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return SavedModel(directory=target, sha256=sha256)


@contextmanager
def _installed_directory(root: Path, task_id: str) -> Iterator[Path | None]:
    """Hold the task's lock as a reader and yield its installed model directory, ``None`` when untrained.

    Raises ``MissingModelLockError`` for a model directory the store did not install.
    """
    if not root.is_dir():
        yield None
        return
    directory = model_directory(root, task_id)
    with _shared_lock(root, task_id) as locked:
        yield directory if locked and directory.is_dir() else None


def has_installed_model(root: Path, task_id: str) -> bool:
    """Whether loading would find a model, judged by the loader's rule without loading it.

    A directory the store did not install counts as no model: loading it raises
    ``MissingModelLockError`` and only retraining replaces it.
    """
    try:
        with _installed_directory(root, task_id) as directory:
            return directory is not None
    except MissingModelLockError:
        return False


def load_model_with_sha256(
    root: Path, task: TaskDefinition, *, expected_sha256: str | None = None
) -> LoadedModel | None:
    """Hash the task's current model directory, then load it, under one shared lock.

    A swap waits for the lock, so the model and the hash always belong to the same
    directory version. The hash comes first: when it is not ``expected_sha256``,
    ``ModelSha256MismatchError`` is raised before any file is parsed. ``None`` when
    the task has never been trained; raises ``MissingModelLockError`` for a model
    directory the store did not install.
    """
    with _installed_directory(root, task.task_id) as directory:
        if directory is None:
            return None
        sha256 = model_directory_sha256(directory)
        if expected_sha256 is not None and sha256 != expected_sha256:
            raise ModelSha256MismatchError(
                f"Model in {directory} hashes to {sha256}, not the expected {expected_sha256}; "
                "it is not servable"
            )
        return LoadedModel(model=_read_model(directory, task), sha256=sha256)


def load_model(root: Path, task: TaskDefinition) -> TaskModel | None:
    """Load the task's current model, or ``None`` when it has never been trained."""
    loaded = load_model_with_sha256(root, task)
    return None if loaded is None else loaded.model


def _read_model(directory: Path, task: TaskDefinition) -> TaskModel:
    """An artifact loads by its declaration; only a legacy task type reads ``[training]``."""
    if (directory / DECLARATION_FILE).is_file():
        declared = read_artifact(directory)
        if declared.declaration.task_id != task.task_id:
            raise ArtifactTaskMismatchError(
                f"Model in {directory} is declared for task "
                f"{declared.declaration.task_id!r}, not {task.task_id!r}"
            )
        return declared
    training = require_training(task)
    if training.task_type in DECLARED_TASK_TYPES:
        raise UndeclaredModelError(
            f"Model in {directory} has no {DECLARATION_FILE}: it predates the artifact format; "
            "retrain the task to replace it"
        )
    # TODO(#476): drop this path once every task type writes the artifact format.
    legacy = cast(LegacyTaskType[Any], get_task_type(training.task_type))
    return legacy.load(directory, training.params, training.weather.fields)
