"""Explicit registry mapping task type names used in task definitions to their adapters.

Every registered task type writes the artifact format (``src/shiro_mlops/ml_tasks/artifact.py``) and passes
the conformance suite in tests/unit/test_task_type_conformance.py.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from shiro_mlops.contracts.task_type import TaskType
from shiro_mlops.task_types.direct_classification import DirectClassification
from shiro_mlops.task_types.recursive_regression import RecursiveRegression
from shiro_mlops.task_types.unsupervised_reconstruction import UnsupervisedReconstruction

TASK_TYPES: Mapping[str, TaskType[Any]] = MappingProxyType(
    {
        task_type.name: task_type
        for task_type in (
            RecursiveRegression(),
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
