"""Desired state (期望狀態): ``serving/<task_id>.toml`` under the repo root, one per ML task.

A file holds only ``pinned_model`` (optional SHA-256 of the model version that must
serve) and ``auto_train`` (whether the training schedule trains). Maintainers change it
by PR (ADR-0020 §2.4). It takes effect without a restart: every reader, the reconciler
sensor and the training schedule, reads it again on each evaluation, so nothing caches it.
The task id is the file name; that ``serving/`` and ``tasks/`` name the same ML tasks is
checked by the offline tests, and so is ``pinned_only_problem``: a task the platform
does not train (no ``[training]``) can serve only a pinned model, so its file must pin
one and cannot turn scheduled training on (ADR-0020 §2.5).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from shiro_mlops.tasks.declaration import SHA256_PATTERN
from shiro_mlops.tasks.definition import TaskDefinition


class ServingStateError(ValueError):
    """A desired-state file is missing, is not TOML, or does not follow the schema."""


class _ServingFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pinned_model: str | None = Field(default=None, pattern=SHA256_PATTERN)
    auto_train: StrictBool


@dataclass(frozen=True)
class ServingState:
    """One ML task's desired state.

    ``pinned_model`` is ``None`` when nothing is pinned: the platform model then serves.
    ``auto_train`` only decides whether ``{task_id}__training_schedule`` trains; a manual
    run of the training job trains regardless.
    """

    task_id: str
    pinned_model: str | None
    auto_train: bool


def serving_state_path(directory: Path, task_id: str) -> Path:
    return directory / f"{task_id}.toml"


def load_serving_state(directory: Path, task_id: str) -> ServingState:
    """Read and validate ``<directory>/<task_id>.toml``."""
    path = serving_state_path(directory, task_id)
    location = f"{directory.name}/{path.name}"
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ServingStateError(f"Cannot read desired state {location}: {error}") from error
    try:
        parsed = _ServingFile.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in issue['loc']) or '<root>'}: {issue['msg']}"
            for issue in error.errors()
        )
        raise ServingStateError(f"Invalid desired state {location}: {problems}") from error
    return ServingState(task_id, pinned_model=parsed.pinned_model, auto_train=parsed.auto_train)


def load_serving_states(directory: Path) -> dict[str, ServingState]:
    """Every desired-state file in ``directory``, keyed by task id."""
    return {
        path.stem: load_serving_state(directory, path.stem)
        for path in sorted(directory.glob("*.toml"))
    }


def pinned_only_problem(task: TaskDefinition, desired: ServingState) -> str | None:
    """Why ``desired`` breaks the rule for a task without ``[training]``; ``None`` when it holds.

    Such a task has no platform model to serve when unpinned, so it must pin a model
    and its ``auto_train`` must be false; it leaves only by delisting (ADR-0020 §2.5).
    """
    if task.training is not None:
        return None
    location = f"serving/{task.task_id}.toml"
    if desired.pinned_model is None:
        return (
            f"{location} must set pinned_model: task {task.task_id!r} has no [training], "
            "so only a pinned model can serve it"
        )
    if desired.auto_train:
        return (
            f"{location} must set auto_train = false: the platform does not train "
            f"task {task.task_id!r}, which has no [training]"
        )
    return None
