"""Each opted-in load-curve task compiles and monitors its own forecast track record."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from dagster import AssetKey, Definitions, build_input_context, materialize

from shiro_mlops.core.io_managers import get_parquet_io_manager
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from tests.helpers import (
    SECOND_LOAD_CURVE_TASK,
    canonical_observation_batch,
    hourly_load_with_weather,
    model_host_on,
    scheduled_run_tags,
    train_and_install_forecast_model,
    two_deployed_load_curve_tasks,
    write_derived_load,
)

TAIPEI = ZoneInfo("Asia/Taipei")
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
HOURS = 24 * 28
TRAIN_AT = datetime(2026, 11, 20, 10, 15)
ISSUE_AT = datetime(2026, 11, 20, 8, 15)
TRACK_RECORD_TICK = datetime(2026, 11, 20, 10, 25, tzinfo=TAIPEI)
MONITORING_TICK = datetime(2026, 11, 20, 11, 0, tzinfo=TAIPEI)
# 目標小時須早於彙整截至時刻 10:00，且晚於發布時刻。
TARGET = datetime(2026, 11, 20, 9, 0)


@pytest.fixture
def two_opted_in_tasks(tmp_path: Path) -> Iterator[dict[str, TaskPipelineNames]]:
    with two_deployed_load_curve_tasks(
        tmp_path, forecast_view_task=DYNAMIC_HORIZON_FORECAST, second_issues=True
    ) as names:
        yield names


@pytest.fixture
def second_task_not_opted_in(tmp_path: Path) -> Iterator[dict[str, TaskPipelineNames]]:
    with two_deployed_load_curve_tasks(
        tmp_path, forecast_view_task=DYNAMIC_HORIZON_FORECAST, second_issues=False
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


def _definitions(repo: TimeSeriesRepository, data_dir: Path) -> Definitions:
    pipelines = build_task_pipelines(deployed_tasks())
    return Definitions(
        assets=[asset for pipeline in pipelines for asset in pipeline.assets],
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        schedules=[schedule for pipeline in pipelines for schedule in pipeline.schedules],
        resources={
            "time_series_repo": repo,
            "io_manager": get_parquet_io_manager(data_dir=data_dir),
        },
    )


def _issue_one_hour(
    repo: TimeSeriesRepository, task_id: str, predicted_load_mw: float, model_sha256: str
) -> None:
    repo.issued_forecast_store.insert(
        task_id,
        IssuedForecast(
            issued_at=ISSUE_AT,
            load_anchor=ISSUE_AT.replace(minute=0) - timedelta(hours=1),
            status="normal",
            model_sha256=model_sha256,
            mlflow_model_version=None,
            steps=(IssuedForecastStep(target_hour=TARGET, predicted_load_mw=predicted_load_mw),),
        ),
    )


def _observe_target(repo: TimeSeriesRepository) -> None:
    write_derived_load(repo.engine, pd.DataFrame({"datetime": [TARGET], "load_mw": [25000.0]}))


def _compile(definitions: Definitions, names: TaskPipelineNames, instance, data_dir: Path) -> dict:
    schedule = definitions.resolve_schedule_def(names.forecast_track_record_schedule)
    materialize(
        [definitions.get_assets_def(names.forecast_track_record)],
        resources=definitions.resources,
        tags=scheduled_run_tags(schedule, TRACK_RECORD_TICK),
        instance=instance,
    )
    return get_parquet_io_manager(data_dir=data_dir).load_input(
        build_input_context(asset_key=AssetKey([names.forecast_track_record]))
    )


def _monitor(definitions: Definitions, names: TaskPipelineNames, instance) -> dict:
    schedule = definitions.resolve_schedule_def(names.monitoring_schedule)
    result = definitions.resolve_job_def(names.monitoring_job).execute_in_process(
        instance=instance, tags=scheduled_run_tags(schedule, MONITORING_TICK)
    )
    assert result.success
    return result.output_for_node(names.monitoring)


def test_two_opted_in_tasks_keep_separate_track_records_and_monitoring_scores(
    two_opted_in_tasks: dict[str, TaskPipelineNames],
    repo: TimeSeriesRepository,
    dagster_instance,
    tmp_path: Path,
) -> None:
    host = model_host_on(repo.engine)
    models = {
        task_id: train_and_install_forecast_model(
            repo, host, as_of=TRAIN_AT, min_training_hours=HOURS, n_estimators=20, task_id=task_id
        )
        for task_id in two_opted_in_tasks
    }
    _issue_one_hour(
        repo, DYNAMIC_HORIZON_FORECAST, 30000.0, models[DYNAMIC_HORIZON_FORECAST].sha256
    )
    _issue_one_hour(repo, SECOND_LOAD_CURVE_TASK, 18000.0, models[SECOND_LOAD_CURVE_TASK].sha256)
    _observe_target(repo)
    definitions = _definitions(repo, tmp_path / "data")

    first = _compile(
        definitions,
        two_opted_in_tasks[DYNAMIC_HORIZON_FORECAST],
        dagster_instance,
        tmp_path / "data",
    )
    second = _compile(
        definitions, two_opted_in_tasks[SECOND_LOAD_CURVE_TASK], dagster_instance, tmp_path / "data"
    )
    first_report = _monitor(
        definitions, two_opted_in_tasks[DYNAMIC_HORIZON_FORECAST], dagster_instance
    )
    second_report = _monitor(
        definitions, two_opted_in_tasks[SECOND_LOAD_CURVE_TASK], dagster_instance
    )

    assert first["accumulated_days"] == 1
    assert second["accumulated_days"] == 1
    assert first_report["track_record"] is not None
    assert second_report["track_record"] is not None
    assert first_report["track_record"]["pairs"] == 1
    assert second_report["track_record"]["pairs"] == 1
    assert first_report["track_record"]["sha256"] == models[DYNAMIC_HORIZON_FORECAST].sha256
    assert second_report["track_record"]["sha256"] == models[SECOND_LOAD_CURVE_TASK].sha256
    assert (
        first_report["track_record"]["core_metric_value"]
        != second_report["track_record"]["core_metric_value"]
    )


def test_a_task_that_did_not_opt_in_has_no_track_record_asset_or_monitoring_score(
    second_task_not_opted_in: dict[str, TaskPipelineNames],
    repo: TimeSeriesRepository,
    dagster_instance,
    tmp_path: Path,
) -> None:
    host = model_host_on(repo.engine)
    train_and_install_forecast_model(
        repo,
        host,
        as_of=TRAIN_AT,
        min_training_hours=HOURS,
        n_estimators=20,
        task_id=SECOND_LOAD_CURVE_TASK,
    )
    definitions = _definitions(repo, tmp_path / "data")
    names = second_task_not_opted_in[SECOND_LOAD_CURVE_TASK]
    graph = {key.to_user_string() for key in definitions.resolve_asset_graph().get_all_asset_keys()}

    report = _monitor(definitions, names, dagster_instance)

    assert names.forecast_track_record not in graph
    assert names.issued_forecast not in graph
    assert report["track_record"] is None
