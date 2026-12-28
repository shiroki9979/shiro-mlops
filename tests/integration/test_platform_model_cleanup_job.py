"""The daily platform model cleanup job (ADR-0020 §2.6) as the deployed definitions run it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from dagster import DagsterInstance, Definitions

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import ActivationStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.platform_model_cleanup import (
    PLATFORM_MODEL_CLEANUP_JOB,
    PLATFORM_MODEL_CLEANUP_SCHEDULE,
    platform_model_cleanup_job,
)
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.tasks.model_store import model_directory
from tests.helpers import record_activation, store_named_model, write_desired_state

TASK = DYNAMIC_HORIZON_FORECAST


@pytest.fixture
def repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Desired states pinning nothing; the shipped task configs stay loaded."""
    deployed_tasks()
    root = tmp_path / "repo"
    monkeypatch.setattr(settings, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    for task_id in deployed_tasks():
        write_desired_state(settings.serving_dir, task_id)
    return root


def _served(repository: TimeSeriesRepository, sha256: str, *, days_ago: int) -> None:
    record_activation(repository.engine, TASK, sha256, at=taiwan_now() - timedelta(days=days_ago))


def test_the_job_removes_a_platform_model_that_stopped_serving_30_days_ago(
    repo_root: Path, test_repo: TimeSeriesRepository
) -> None:
    old = store_named_model(settings.models_dir, TASK, "old")
    current = store_named_model(settings.models_dir, TASK, "current")
    _served(test_repo, old, days_ago=100)
    _served(test_repo, current, days_ago=31)
    job = Definitions(
        jobs=[platform_model_cleanup_job], resources={"time_series_repo": test_repo}
    ).resolve_job_def(PLATFORM_MODEL_CLEANUP_JOB)

    result = job.execute_in_process(instance=DagsterInstance.ephemeral())

    assert result.success
    assert not model_directory(settings.models_dir, TASK, old).exists()
    assert model_directory(settings.models_dir, TASK, current).is_dir()
    assert len(ActivationStore(test_repo.engine).history(TASK)) == 2


def test_the_cleanup_runs_daily_in_taiwan_time() -> None:
    schedule = defs.resolve_schedule_def(PLATFORM_MODEL_CLEANUP_SCHEDULE)

    assert schedule.job_name == PLATFORM_MODEL_CLEANUP_JOB
    assert schedule.execution_timezone == "Asia/Taipei"
    assert schedule.cron_schedule == "50 3 * * *"
