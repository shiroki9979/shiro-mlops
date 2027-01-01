"""Each opted-in load-curve task compiles and monitors its own forecast track record."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from dagster import AssetKey, Definitions, build_input_context, materialize

from shiro_mlops.core.config import settings
from shiro_mlops.core.io_managers import get_parquet_io_manager
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from tests.helpers import (
    canonical_observation_batch,
    hourly_load_with_weather,
    model_host_on,
    scheduled_run_tags,
    train_and_install_forecast_model,
    write_derived_load,
    write_desired_state,
)

TAIPEI = ZoneInfo("Asia/Taipei")
SECOND_TASK = "evening_peak_forecast"
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
HOURS = 24 * 28
TRAIN_AT = datetime(2026, 11, 20, 10, 15)
ISSUE_AT = datetime(2026, 11, 20, 8, 15)
TRACK_RECORD_TICK = datetime(2026, 11, 20, 10, 25, tzinfo=TAIPEI)
MONITORING_TICK = datetime(2026, 11, 20, 11, 0, tzinfo=TAIPEI)
# 目標小時須早於彙整截至時刻 10:00，且晚於發布時刻。
TARGET = datetime(2026, 11, 20, 9, 0)


def _install_two_load_curve_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, second_opts_in: bool
) -> Iterator[dict[str, TaskPipelineNames]]:
    root = tmp_path / "repo"
    tasks = root / "tasks"
    tasks.mkdir(parents=True)
    shipped = (Path(__file__).parents[2] / "tasks" / f"{DYNAMIC_HORIZON_FORECAST}.toml").read_text(
        encoding="utf-8"
    )
    (tasks / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text(shipped, encoding="utf-8")
    second = shipped.replace(
        f'task_id = "{DYNAMIC_HORIZON_FORECAST}"', f'task_id = "{SECOND_TASK}"'
    ).replace("forecast_view = true", "forecast_view = false")
    if not second_opts_in:
        second = second.replace("issued_forecast = true", "issued_forecast = false")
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
def two_opted_in_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, TaskPipelineNames]]:
    yield from _install_two_load_curve_tasks(tmp_path, monkeypatch, second_opts_in=True)


@pytest.fixture
def second_task_not_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, TaskPipelineNames]]:
    yield from _install_two_load_curve_tasks(tmp_path, monkeypatch, second_opts_in=False)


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
    _issue_one_hour(repo, SECOND_TASK, 18000.0, models[SECOND_TASK].sha256)
    _observe_target(repo)
    definitions = _definitions(repo, tmp_path / "data")

    first = _compile(
        definitions,
        two_opted_in_tasks[DYNAMIC_HORIZON_FORECAST],
        dagster_instance,
        tmp_path / "data",
    )
    second = _compile(
        definitions, two_opted_in_tasks[SECOND_TASK], dagster_instance, tmp_path / "data"
    )
    first_report = _monitor(
        definitions, two_opted_in_tasks[DYNAMIC_HORIZON_FORECAST], dagster_instance
    )
    second_report = _monitor(definitions, two_opted_in_tasks[SECOND_TASK], dagster_instance)

    assert first["accumulated_days"] == 1
    assert second["accumulated_days"] == 1
    assert first_report["track_record"] is not None
    assert second_report["track_record"] is not None
    assert first_report["track_record"]["pairs"] == 1
    assert second_report["track_record"]["pairs"] == 1
    assert first_report["track_record"]["sha256"] == models[DYNAMIC_HORIZON_FORECAST].sha256
    assert second_report["track_record"]["sha256"] == models[SECOND_TASK].sha256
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
        task_id=SECOND_TASK,
    )
    definitions = _definitions(repo, tmp_path / "data")
    names = second_task_not_opted_in[SECOND_TASK]
    graph = {key.to_user_string() for key in definitions.resolve_asset_graph().get_all_asset_keys()}

    report = _monitor(definitions, names, dagster_instance)

    assert names.forecast_track_record not in graph
    assert names.issued_forecast not in graph
    assert report["track_record"] is None
