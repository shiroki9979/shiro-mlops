"""The daily platform model cleanup job (ADR-0020 §2.6) as the deployed definitions run it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from dagster import DagsterInstance, Definitions, ExecuteInProcessResult

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import ActivationStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.model_store import model_directory
from shiro_mlops.ml_tasks.serving_state import ServingStateError
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.platform_model_cleanup import (
    PLATFORM_MODEL_CLEANUP_JOB,
    PLATFORM_MODEL_CLEANUP_SCHEDULE,
    platform_model_cleanup_job,
)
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


def _run_cleanup(repository: TimeSeriesRepository) -> ExecuteInProcessResult:
    job = Definitions(
        jobs=[platform_model_cleanup_job], resources={"time_series_repo": repository}
    ).resolve_job_def(PLATFORM_MODEL_CLEANUP_JOB)
    return job.execute_in_process(instance=DagsterInstance.ephemeral())


def test_the_job_removes_a_platform_model_that_stopped_serving_30_days_ago(
    repo_root: Path, test_repo: TimeSeriesRepository
) -> None:
    old = store_named_model(settings.models_dir, TASK, "old")
    current = store_named_model(settings.models_dir, TASK, "current")
    _served(test_repo, old, days_ago=100)
    _served(test_repo, current, days_ago=31)

    result = _run_cleanup(test_repo)

    assert result.success
    assert not model_directory(settings.models_dir, TASK, old).exists()
    assert model_directory(settings.models_dir, TASK, current).is_dir()
    assert len(ActivationStore(test_repo.engine).history(TASK)) == 2


def test_an_invalid_desired_state_fails_the_run_before_anything_is_removed(
    repo_root: Path, test_repo: TimeSeriesRepository
) -> None:
    """The file is another task's, cleaned up last; the first task's old model still stays."""
    old = store_named_model(settings.models_dir, TASK, "old")
    _served(test_repo, old, days_ago=100)
    _served(test_repo, store_named_model(settings.models_dir, TASK, "current"), days_ago=31)
    last = max(deployed_tasks())
    (settings.serving_dir / f"{last}.toml").write_text("auto_train = 1\n", encoding="utf-8")

    with pytest.raises(ServingStateError, match=f"serving/{last}.toml"):
        _run_cleanup(test_repo)

    assert last != TASK
    assert model_directory(settings.models_dir, TASK, old).is_dir()


def test_the_cleanup_runs_daily_in_taiwan_time() -> None:
    schedule = defs.resolve_schedule_def(PLATFORM_MODEL_CLEANUP_SCHEDULE)

    assert schedule.job_name == PLATFORM_MODEL_CLEANUP_JOB
    assert schedule.execution_timezone == "Asia/Taipei"
    assert schedule.cron_schedule == "50 3 * * *"
