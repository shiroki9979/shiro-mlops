"""The deployed task definitions, ``tasks/*.toml`` under the repo root, loaded once per process.

Definitions live in the mounted worktree, not the image, so adding a task needs no
rebuild, only a restart. A bad definition fails the first call, which Dagster and
the API make at startup.
"""

from __future__ import annotations

from functools import cache

from shiro_mlops.core.config import settings
from shiro_mlops.ml_tasks.definition import TaskDefinition, load_task_definitions

# /predict 為此任務的別名（ADR-0009），故服務層需以 id 指名。
DYNAMIC_HORIZON_FORECAST = "dynamic_horizon_forecast"


class UnknownTaskError(LookupError):
    """No deployed task definition has the requested task id."""


@cache
def deployed_tasks() -> dict[str, TaskDefinition]:
    """All deployed task definitions keyed by task id, validated against the CWA catalog."""
    return load_task_definitions(settings.tasks_dir, settings.cwa_locations)


def deployed_task(task_id: str) -> TaskDefinition:
    """One deployed task definition; unknown ids fail loudly."""
    tasks = deployed_tasks()
    if task_id not in tasks:
        raise UnknownTaskError(f"Unknown task {task_id!r}; deployed tasks: {sorted(tasks)}")
    return tasks[task_id]
