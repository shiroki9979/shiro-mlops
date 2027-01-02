"""Two opted-in load-curve tasks issue independently at the same issue time."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dagster import Definitions

from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from tests.helpers import (
    SECOND_LOAD_CURVE_TASK,
    canonical_observation_batch,
    hourly_load_with_weather,
    model_host_on,
    runs_start_at,
    scheduled_run_tags,
    train_and_install_forecast_model,
    two_deployed_load_curve_tasks,
    write_derived_load,
)

TAIPEI = ZoneInfo("Asia/Taipei")
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
HOURS = 24 * 28
TICK = datetime(2026, 11, 20, 10, 15, tzinfo=TAIPEI)
ISSUED_AT = datetime(2026, 11, 20, 10, 15)
# 09:00 起點落後 10:15 為 1 小時 15 分：門檻 3 小時仍接受，門檻 1 小時視為過舊。
ACCEPTING_LAG_HOURS = 3
STRICT_LAG_HOURS = 1


@pytest.fixture
def two_load_curve_tasks(tmp_path: Path) -> Iterator[dict[str, TaskPipelineNames]]:
    with two_deployed_load_curve_tasks(
        tmp_path,
        forecast_view_task=DYNAMIC_HORIZON_FORECAST,
        second_stale_lag_hours=ACCEPTING_LAG_HOURS,
    ) as names:
        yield names


@pytest.fixture
def two_load_curve_tasks_with_a_strict_lag(
    tmp_path: Path,
) -> Iterator[dict[str, TaskPipelineNames]]:
    with two_deployed_load_curve_tasks(
        tmp_path,
        forecast_view_task=DYNAMIC_HORIZON_FORECAST,
        second_stale_lag_hours=STRICT_LAG_HOURS,
    ) as names:
        yield names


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
    tags = scheduled_run_tags(schedule, TICK, instance, {"time_series_repo": repo})
    job = definitions.resolve_job_def(names.issued_forecast_job)
    with pytest.MonkeyPatch.context() as patch:
        runs_start_at(patch, instance, TICK)
        return job.execute_in_process(instance=instance, tags=tags, raise_on_error=False)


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
    assert store.fetch(SECOND_LOAD_CURVE_TASK, ISSUED_AT) is not None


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
        definitions,
        repo,
        dagster_instance,
        two_load_curve_tasks_with_a_strict_lag[SECOND_LOAD_CURVE_TASK],
    )

    assert first.success
    assert not second.success
    store = repo.issued_forecast_store
    assert store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is not None
    assert store.fetch(SECOND_LOAD_CURVE_TASK, ISSUED_AT) is None
