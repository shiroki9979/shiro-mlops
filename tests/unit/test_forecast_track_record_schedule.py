"""Contract tests for the forecast track record schedule and job (ADR-0013 §2.3)."""

from datetime import datetime
from zoneinfo import ZoneInfo

from dagster import DefaultScheduleStatus, build_schedule_context, materialize

from shiro_mlops.core.io_managers import get_parquet_io_manager
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.execution_origin import SCHEDULE_NAME_TAG, SCHEDULED_TICK_TAG
from shiro_mlops.pipelines.schedules import (
    CWA_INGESTION_ASSETS,
    HOURLY_ACTUAL_LOAD_ASSET,
    TAIPOWER_REALTIME_SNAPSHOT_ASSETS,
)
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from tests.helpers import (
    forecast_track_record_definitions,
    scheduler_launch_tags,
    selected_asset_names,
)

# 2026-11-20 02:25 UTC 即台灣 10:25，排在發布（:15）之後。
TICK = datetime(2026, 11, 20, 2, 25, tzinfo=ZoneInfo("UTC"))
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
forecast_track_record, forecast_track_record_job, forecast_track_record_schedule = (
    forecast_track_record_definitions()
)


def _evaluate(tick: datetime | None = TICK):
    if tick is None:
        return forecast_track_record_schedule.evaluate_tick(build_schedule_context())
    context = build_schedule_context(scheduled_execution_time=tick)
    return forecast_track_record_schedule.evaluate_tick(context)


def test_schedule_compiles_at_twenty_five_past_every_taiwan_hour() -> None:
    schedule = defs.resolve_schedule_def(NAMES.forecast_track_record_schedule)

    assert schedule.cron_schedule == "25 * * * *"
    assert schedule.execution_timezone == "Asia/Taipei"
    assert schedule.job_name == NAMES.forecast_track_record_job


def test_schedule_is_off_until_an_operator_turns_it_on() -> None:
    """Like every schedule here, compiling starts only once the deployment enables it."""
    schedule = defs.resolve_schedule_def(NAMES.forecast_track_record_schedule)

    assert schedule.default_status == DefaultScheduleStatus.STOPPED


def test_schedule_tags_the_run_with_its_taiwan_local_tick() -> None:
    """The tick reaches the asset as a run tag, never as config an operator could type in."""
    [request] = _evaluate().run_requests

    assert request.run_key == "2026-11-20T10:25:00"
    assert request.tags == {
        SCHEDULE_NAME_TAG: NAMES.forecast_track_record_schedule,
        SCHEDULED_TICK_TAG: "2026-11-20T10:25:00",
    }
    assert not request.run_config


def test_scheduled_run_cuts_off_at_the_taiwan_local_tick_hour(
    test_repo: TimeSeriesRepository, dagster_instance, tmp_path
) -> None:
    [request] = _evaluate().run_requests

    result = materialize(
        [forecast_track_record],
        resources={
            "time_series_repo": test_repo,
            "io_manager": get_parquet_io_manager(data_dir=tmp_path),
        },
        tags=scheduler_launch_tags(request),
        instance=dagster_instance,
    )

    artifact = result.output_for_node(NAMES.forecast_track_record)
    assert artifact["cutoff"] == "2026-11-20T10:00:00"
    assert artifact["accumulated_days"] == 0


def test_schedule_evaluated_without_a_tick_lets_the_run_use_its_creation_hour() -> None:
    """A manual evaluation has no tick to deduplicate on; the asset falls back to now."""
    [request] = _evaluate(tick=None).run_requests

    assert request.run_key is None
    assert SCHEDULED_TICK_TAG not in request.tags
    assert not request.run_config


def test_job_selects_only_the_track_record_never_ingestion_or_issuing() -> None:
    selected = selected_asset_names(forecast_track_record_job)

    assert selected == {NAMES.forecast_track_record}
    assert selected.isdisjoint(TAIPOWER_REALTIME_SNAPSHOT_ASSETS)
    assert selected.isdisjoint(CWA_INGESTION_ASSETS)
    assert HOURLY_ACTUAL_LOAD_ASSET not in selected
    assert NAMES.issued_forecast not in selected


def test_job_retries_because_every_compilation_recomputes_from_scratch() -> None:
    """Unlike issuing, a retried compilation reads the same window and overwrites nothing kept."""
    job = defs.resolve_job_def(NAMES.forecast_track_record_job)

    policy = job.op_retry_policy
    assert policy is not None
    assert policy.max_retries > 0
