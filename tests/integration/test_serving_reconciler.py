"""The ``serving_reconciler`` sensor and the smoke check: how one tick runs the reconciliations.

What each reconciliation decides is tested on ``ModelVersions`` itself
(``tests/unit/test_model_versions_reconciliation.py``). Here one tick of the deployed
sensor goes through the deployed ML tasks in task id order, writes what is verified and
reports every outcome, while the smoke check reports the same decision without writing
(docs/reference/dagster-schedules.md, item 11).
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from dagster import DagsterInstance, build_sensor_context

from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import ActivationStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.ml_tasks.reconciler import ReconcileRejection
from shiro_mlops.ml_tasks.serving_state import ServingStateError
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.serving_reconciler import RECONCILER_SENSOR
from shiro_mlops.pipelines.smoke_check import (
    CheckResult,
    CheckStatus,
    Deployment,
    check_desired_states,
)
from tests.helpers import (
    fixture_clock,
    record_verdict,
    store_golden_artifact,
    write_desired_state,
)

TASK = DYNAMIC_HORIZON_FORECAST
WON_AT = datetime(2026, 11, 1, 1, 0)


@pytest.fixture(autouse=True)
def repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The shipped task configs under a repo root whose ``serving/`` pins nothing."""
    root = tmp_path / "repo"
    shutil.copytree(Path(__file__).parents[2] / "tasks", root / "tasks")
    monkeypatch.setattr(settings, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    deployed_tasks.cache_clear()
    for task_id in deployed_tasks():
        write_desired_state(settings.serving_dir, task_id)
    yield root
    deployed_tasks.cache_clear()


def _platform_model_that_won(repository: TimeSeriesRepository) -> str:
    """Store a platform model of ``TASK`` that passed the gate and does not serve yet."""
    sha256 = store_golden_artifact(settings.models_dir, TASK)
    record_verdict(repository.engine, TASK, sha256, at=WON_AT)
    return sha256


def _tick(repository: TimeSeriesRepository) -> str:
    """Evaluate one reconciler tick as the daemon would; return its skip message."""
    with DagsterInstance.ephemeral() as instance:
        context = build_sensor_context(
            instance=instance, resources={"time_series_repo": repository}
        )
        result = defs.resolve_sensor_def(RECONCILER_SENSOR).evaluate_tick(context)
    assert not result.run_requests
    return result.skip_message or ""


def _served(repository: TimeSeriesRepository) -> list[str]:
    return [recorded.model_sha256 for recorded in ActivationStore(repository.engine).history(TASK)]


def _desired_state_check(repository: TimeSeriesRepository) -> CheckResult:
    deployment = Deployment(defs, repository, DagsterInstance.ephemeral(), fixture_clock())
    (result,) = check_desired_states(deployment, {TASK: deployed_task(TASK)})
    return result


def test_a_tick_reports_every_deployed_task_on_its_own_line_in_task_id_order(
    test_repo: TimeSeriesRepository,
) -> None:
    winner = _platform_model_that_won(test_repo)

    lines = _tick(test_repo).splitlines()

    assert [line.split(": ")[0] for line in lines] == sorted(deployed_tasks())
    reported = {line.split(": ")[0]: line for line in lines}
    assert reported.pop(TASK).startswith(f"{TASK}: activated: platform model {winner} is verified")
    assert reported
    for task_id, line in reported.items():
        assert line.startswith(f"{task_id}: nothing to serve: ")


def test_a_tick_activates_what_the_smoke_check_only_plans(test_repo: TimeSeriesRepository) -> None:
    winner = _platform_model_that_won(test_repo)

    planned = _desired_state_check(test_repo)
    after_plan = _served(test_repo)
    _tick(test_repo)
    after_tick = _served(test_repo)
    again = _tick(test_repo)

    assert planned.status is CheckStatus.WAIT
    assert planned.detail.startswith(f"pending: platform model {winner} is verified")
    assert (after_plan, after_tick) == ([], [winner])
    assert f"{TASK}: in effect: {winner} serves as desired" in again
    assert _served(test_repo) == [winner]
    assert _desired_state_check(test_repo).status is CheckStatus.PASS


def test_without_a_platform_model_the_smoke_check_waits(test_repo: TimeSeriesRepository) -> None:
    assert _desired_state_check(test_repo).status is CheckStatus.WAIT


def test_a_rejection_is_reported_with_its_code_and_fails_the_smoke_check(
    test_repo: TimeSeriesRepository,
) -> None:
    missing = "e" * 64
    write_desired_state(settings.serving_dir, TASK, pinned=missing)

    message = _tick(test_repo)
    check = _desired_state_check(test_repo)

    rejected = f"rejected {ReconcileRejection.MODEL_NOT_STORED.value}: "
    assert f"{TASK}: {rejected}" in message
    assert check.status is CheckStatus.FAIL
    assert check.detail.startswith(rejected)
    assert missing in check.detail
    assert _served(test_repo) == []


def test_an_invalid_desired_state_fails_the_tick_once_the_tasks_before_it_are_reconciled(
    test_repo: TimeSeriesRepository,
) -> None:
    winner = _platform_model_that_won(test_repo)
    first, *_, last = sorted(deployed_tasks())
    (settings.serving_dir / f"{last}.toml").write_text("auto_train = 1\n", encoding="utf-8")

    with pytest.raises(ServingStateError, match=f"serving/{last}.toml"):
        _tick(test_repo)

    assert first == TASK
    assert _served(test_repo) == [winner]


def test_an_invalid_desired_state_fails_the_smoke_check_with_its_reason(
    test_repo: TimeSeriesRepository,
) -> None:
    (settings.serving_dir / f"{TASK}.toml").write_text("auto_train = 1\n", encoding="utf-8")

    check = _desired_state_check(test_repo)

    assert check.status is CheckStatus.FAIL
    assert check.detail.startswith(f"Cannot reconcile serving/{TASK}.toml: ")
    assert "auto_train" in check.detail


def test_a_delisted_task_is_no_longer_reconciled(
    test_repo: TimeSeriesRepository, repo_root: Path
) -> None:
    """A later winner of the delisted task would be activated if the task were still reconciled."""
    serving = _platform_model_that_won(test_repo)
    _tick(test_repo)
    before = _served(test_repo)
    later = store_golden_artifact(settings.models_dir, TASK, training_cutoff="2026-09-20T02:00:00")
    record_verdict(test_repo.engine, TASK, later, serving, at=WON_AT + timedelta(days=1))
    (repo_root / "tasks" / f"{TASK}.toml").unlink()
    (settings.serving_dir / f"{TASK}.toml").unlink()
    deployed_tasks.cache_clear()

    message = _tick(test_repo)

    assert message
    assert TASK not in message
    assert before == [serving]
    assert _served(test_repo) == before
