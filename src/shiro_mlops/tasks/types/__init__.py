"""Explicit registry mapping task type names used in task definitions to their adapters.

``DECLARED_TASK_TYPES`` holds the task types whose models are artifacts
(``tasks/artifact.py``); the others still save ``metadata.json`` and are served from
``[training]``. TODO(#476): every task type writes the artifact format, and the two
registries become one.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from shiro_mlops.tasks.types.base import DeclaredTaskType, TaskType
from shiro_mlops.tasks.types.direct_classification import DirectClassification
from shiro_mlops.tasks.types.recursive_regression import RecursiveRegression
from shiro_mlops.tasks.types.unsupervised_reconstruction import UnsupervisedReconstruction

DECLARED_TASK_TYPES: Mapping[str, DeclaredTaskType[Any]] = MappingProxyType(
    {task_type.name: task_type for task_type in (RecursiveRegression(),)}
)

TASK_TYPES: Mapping[str, TaskType[Any]] = MappingProxyType(
    {
        task_type.name: task_type
        for task_type in (
            DECLARED_TASK_TYPES[RecursiveRegression.name],
            DirectClassification(),
            UnsupervisedReconstruction(),
        )
    }
)


class UnknownTaskTypeError(LookupError):
    """A task definition or declaration names a task type that is not registered."""


def get_task_type(name: str) -> TaskType[Any]:
    """Return the registered task type adapter for ``name``."""
    try:
        return TASK_TYPES[name]
    except KeyError:
        raise UnknownTaskTypeError(
            f"Unknown task type {name!r}; registered task types: {sorted(TASK_TYPES)}"
        ) from None


def get_declared_task_type(name: str) -> DeclaredTaskType[Any]:
    """The task type adapter that loads artifacts declaring ``name``."""
    try:
        return DECLARED_TASK_TYPES[name]
    except KeyError:
        raise UnknownTaskTypeError(
            f"Task type {name!r} does not load the artifact format; task types that do: "
            f"{sorted(DECLARED_TASK_TYPES)}"
        ) from None
