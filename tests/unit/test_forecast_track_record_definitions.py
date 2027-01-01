"""The deployed forecast track record asset: its lineage and which jobs leave it out."""

from dagster import AssetKey

from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from tests.helpers import (
    forecast_track_record_definitions,
    issued_forecast_definitions,
    selected_asset_names,
    task_jobs,
)

NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
_, issued_forecast_job, _ = issued_forecast_definitions()
_, forecast_track_record_job, _ = forecast_track_record_definitions()


def test_track_record_lineage_depends_on_issued_forecasts_and_hourly_load() -> None:
    node = defs.resolve_asset_graph().get(AssetKey(NAMES.forecast_track_record))

    assert {key.to_user_string() for key in node.parent_keys} == {
        NAMES.issued_forecast,
        "raw_taipower_load",
    }


def test_issuing_and_task_jobs_never_compile_the_track_record() -> None:
    for job in [issued_forecast_job, *task_jobs()]:
        assert NAMES.forecast_track_record not in selected_asset_names(job), job.name
