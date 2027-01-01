"""Two opted-in load-curve tasks issue independently at the same issue time."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dagster import Definitions, build_schedule_context

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from tests.helpers import (
    canonical_observation_batch,
    hourly_load_with_weather,
    model_host_on,
    runs_start_at,
    scheduler_launch_tags,
    train_and_install_forecast_model,
    write_derived_load,
    write_desired_state,
)

TAIPEI = ZoneInfo("Asia/Taipei")
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
HOURS = 24 * 28
TICK = datetime(2026, 11, 20, 10, 15, tzinfo=TAIPEI)
ISSUED_AT = datetime(2026, 11, 20, 10, 15)
SECOND_TASK = "evening_peak_forecast"
# 09:00 起點落後 10:15 為 1 小時 15 分：門檻 3 小時仍接受，門檻 1 小時視為過舊。
SECOND_TASK_STALE_LAG_HOURS = 1


def _install_two_load_curve_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, second_stale_lag_hours: int
) -> Iterator[dict[str, TaskPipelineNames]]:
    """A temporary repo root whose two load-curve tasks both opt into issued forecasts."""
    root = tmp_path / "repo"
    tasks = root / "tasks"
    tasks.mkdir(parents=True)
    shipped = (Path(__file__).parents[2] / "tasks" / f"{DYNAMIC_HORIZON_FORECAST}.toml").read_text(
        encoding="utf-8"
    )
    (tasks / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text(shipped, encoding="utf-8")
    second = (
        shipped.replace(f'task_id = "{DYNAMIC_HORIZON_FORECAST}"', f'task_id = "{SECOND_TASK}"')
        .replace(
            "stale_anchor_max_lag_hours = 3",
            f"stale_anchor_max_lag_hours = {second_stale_lag_hours}",
        )
        .replace("forecast_view = true", "forecast_view = false")
    )
    (tasks / f"{SECOND_TASK}.toml").write_text(second, encoding="utf-8")
    monkeypatch.setattr(settings, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    deployed_tasks.cache_clear()
    for task_id in deployed_tasks():
        write_desired_state(settings.serving_dir, task_id)
    yield {
        DYNAMIC_HORIZON_FORECAST: TaskPipelineNames(DYNAMIC_HORIZON_FORECAST),
        SECOND_TASK: TaskPipelineNames(SECOND_TASK),
    }
    deployed_tasks.cache_clear()


@pytest.fixture
def two_load_curve_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, TaskPipelineNames]]:
    yield from _install_two_load_curve_tasks(tmp_path, monkeypatch, second_stale_lag_hours=3)


@pytest.fixture
def two_load_curve_tasks_with_a_strict_lag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, TaskPipelineNames]]:
    yield from _install_two_load_curve_tasks(
        tmp_path, monkeypatch, second_stale_lag_hours=SECOND_TASK_STALE_LAG_HOURS
    )


@pytest.fixture
def repo(test_repo: TimeSeriesRepository) -> TimeSeriesRepository:
    load, weather = hourly_load_with_weather(HOURS, LOAD_ANCHOR)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return test_repo


def _definitions(repo: TimeSeriesRepository) -> Definitions:
    pipelines = build_task_pipelines(deployed_tasks())
    return Definitions(
        assets=[asset for pipeline in pipelines for asset in pipeline.assets],
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        schedules=[schedule for pipeline in pipelines for schedule in pipeline.schedules],
        resources={"time_series_repo": repo},
    )


def _issue(
    definitions: Definitions, repo: TimeSeriesRepository, instance, names: TaskPipelineNames
):
    schedule = definitions.resolve_schedule_def(names.issued_forecast_schedule)
    execution = schedule.evaluate_tick(
        build_schedule_context(
            instance=instance, scheduled_execution_time=TICK, resources={"time_series_repo": repo}
        )
    )
    [request] = execution.run_requests
    job = definitions.resolve_job_def(names.issued_forecast_job)
    with pytest.MonkeyPatch.context() as patch:
        runs_start_at(patch, instance, TICK)
        return job.execute_in_process(
            instance=instance, tags=scheduler_launch_tags(request), raise_on_error=False
        )


def test_two_opted_in_tasks_each_keep_their_own_issued_forecast(
    two_load_curve_tasks: dict[str, TaskPipelineNames],
    repo: TimeSeriesRepository,
    dagster_instance,
) -> None:
    host = model_host_on(repo.engine)
    for task_id in two_load_curve_tasks:
        train_and_install_forecast_model(
            repo, host, as_of=ISSUED_AT, min_training_hours=HOURS, n_estimators=20, task_id=task_id
        )
    definitions = _definitions(repo)

    for names in two_load_curve_tasks.values():
        result = _issue(definitions, repo, dagster_instance, names)
        assert result.success, names.task_id

    store = repo.issued_forecast_store
    assert store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is not None
    assert store.fetch(SECOND_TASK, ISSUED_AT) is not None


def test_a_stale_load_origin_stops_one_task_without_blocking_the_other(
    two_load_curve_tasks_with_a_strict_lag: dict[str, TaskPipelineNames],
    repo: TimeSeriesRepository,
    dagster_instance,
) -> None:
    host = model_host_on(repo.engine)
    for task_id in two_load_curve_tasks_with_a_strict_lag:
        train_and_install_forecast_model(
            repo, host, as_of=ISSUED_AT, min_training_hours=HOURS, n_estimators=20, task_id=task_id
        )
    definitions = _definitions(repo)

    first = _issue(
        definitions,
        repo,
        dagster_instance,
        two_load_curve_tasks_with_a_strict_lag[DYNAMIC_HORIZON_FORECAST],
    )
    second = _issue(
        definitions, repo, dagster_instance, two_load_curve_tasks_with_a_strict_lag[SECOND_TASK]
    )

    assert first.success
    assert not second.success
    store = repo.issued_forecast_store
    assert store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is not None
    assert store.fetch(SECOND_TASK, ISSUED_AT) is None
