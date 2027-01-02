"""Two load-curve tasks: the Forecast View export reads the one the task definition names."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from dagster import Definitions, materialize

from shiro_mlops.core.config import settings
from shiro_mlops.core.forecast_view_publisher import ForecastViewPublisher
from shiro_mlops.core.io_managers import get_parquet_io_manager
from shiro_mlops.data.forecast_view import (
    FORECAST_TRACK_RECORD_FILE,
    LATEST_ISSUED_FORECAST_FILE,
)
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.pipelines.forecast_view_export import (
    FORECAST_VIEW_EXPORT_ASSET,
    build_forecast_view_export,
    forecast_view_export_pipeline,
)
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from tests.helpers import (
    SECOND_LOAD_CURVE_TASK,
    scheduled_run_tags,
    two_deployed_load_curve_tasks,
    write_derived_load,
)

TAIPEI = ZoneInfo("Asia/Taipei")
# 動態視界預報連續 8 日發布，預報實績滿 7 天；第二個任務只有一日，累積不足。
FIRST_ISSUE = datetime(2026, 11, 12, 9, 15)
SECOND_ISSUE = datetime(2026, 11, 20, 8, 15)
SECOND_TARGET = datetime(2026, 11, 20, 9, 0)
TRACK_RECORD_TICK = datetime(2026, 11, 20, 10, 25, tzinfo=TAIPEI)
CUTOFF = datetime(2026, 11, 20, 10, 0)


@pytest.fixture
def second_task_named(tmp_path: Path) -> Iterator[None]:
    with two_deployed_load_curve_tasks(tmp_path, forecast_view_task=SECOND_LOAD_CURVE_TASK):
        yield


@pytest.fixture
def no_task_named(tmp_path: Path) -> Iterator[None]:
    with two_deployed_load_curve_tasks(tmp_path, forecast_view_task=None):
        yield


def _issue(
    repo: TimeSeriesRepository,
    task_id: str,
    issued_at: datetime,
    predicted_load_mw: float,
    *,
    steps: int = 4,
) -> None:
    anchor = issued_at.replace(minute=0) - timedelta(hours=1)
    repo.issued_forecast_store.insert(
        task_id,
        IssuedForecast(
            issued_at=issued_at,
            load_anchor=anchor,
            status="normal",
            model_sha256="c" * 64,
            mlflow_model_version=None,
            steps=tuple(
                IssuedForecastStep(
                    target_hour=anchor + timedelta(hours=k), predicted_load_mw=predicted_load_mw
                )
                for k in range(1, steps + 1)
            ),
        ),
    )


def _published(data_dir: Path, name: str) -> dict:
    return json.loads((data_dir / "published" / name).read_text(encoding="utf-8"))


def test_export_reads_the_named_task_when_two_load_curve_tasks_coexist(
    second_task_named: None,
    test_repo: TimeSeriesRepository,
    tmp_path: Path,
    dagster_instance,
) -> None:
    for day in range(8):
        _issue(
            test_repo,
            DYNAMIC_HORIZON_FORECAST,
            FIRST_ISSUE + timedelta(days=day),
            30000.0,
            steps=168,
        )
    _issue(test_repo, SECOND_LOAD_CURVE_TASK, SECOND_ISSUE, 18000.0)
    hours = [CUTOFF - timedelta(hours=offset) for offset in range(1, 200)]
    write_derived_load(
        test_repo.engine, pd.DataFrame({"datetime": hours, "load_mw": [25000.0] * len(hours)})
    )
    pipelines = build_task_pipelines(deployed_tasks())
    export = build_forecast_view_export(deployed_task(SECOND_LOAD_CURVE_TASK))
    data_dir = tmp_path / "data"
    resources = {
        "time_series_repo": test_repo,
        "io_manager": get_parquet_io_manager(data_dir=data_dir),
        "forecast_view_publisher": ForecastViewPublisher.from_settings(settings),
    }
    definitions = Definitions(
        assets=[*(asset for pipeline in pipelines for asset in pipeline.assets), export],
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        schedules=[schedule for pipeline in pipelines for schedule in pipeline.schedules],
        resources=resources,
    )
    track_records = [
        definitions.get_assets_def(TaskPipelineNames(task_id).forecast_track_record)
        for task_id in (DYNAMIC_HORIZON_FORECAST, SECOND_LOAD_CURVE_TASK)
    ]
    for task_id, track_record in zip(
        (DYNAMIC_HORIZON_FORECAST, SECOND_LOAD_CURVE_TASK), track_records, strict=True
    ):
        names = TaskPipelineNames(task_id)
        materialize(
            [track_record],
            resources=resources,
            tags=scheduled_run_tags(
                definitions.resolve_schedule_def(names.forecast_track_record_schedule),
                TRACK_RECORD_TICK,
            ),
            instance=dagster_instance,
        )

    result = materialize(
        [export, *track_records],
        selection=[FORECAST_VIEW_EXPORT_ASSET],
        resources=resources,
        instance=dagster_instance,
    )

    assert result.success
    latest = _published(data_dir, LATEST_ISSUED_FORECAST_FILE)
    assert latest["issued_at"] == "2026-11-20T08:15:00+08:00"
    assert latest["steps"][0]["predicted_load_mw"] == 18000.0
    record = _published(data_dir, FORECAST_TRACK_RECORD_FILE)
    assert record["accumulated_days"] == 1
    assert record["metrics"] is None


def test_export_does_not_run_when_no_task_names_the_forecast_view(no_task_named: None) -> None:
    assets, jobs, schedules = forecast_view_export_pipeline()

    assert assets == ()
    assert jobs == ()
    assert schedules == ()
