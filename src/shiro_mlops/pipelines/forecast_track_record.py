"""The forecast track record: issued forecasts against valid hourly observations (ADR-0013 §2.2–2.3).

The cutoff is the run's as_of floored to the hour: the tick for a run a schedule
tick launched, otherwise the run's creation time, so a retry in the same run
compiles the same window. Every run recompiles the whole window from the
database and keeps no earlier result, so manual runs, retries and re-executions
are all safe; unlike issuing, the job therefore has a retry policy.

The task asset factory generates one asset, job and schedule per task whose
definition sets ``[downstream] issued_forecast``. Pairing uses only that task's
issued forecasts and that task's prediction subject. The asset depends on
``{task_id}__issued_forecast`` and the hourly actual load for lineage only and
runs neither; its job is separate from the issuing jobs, so compiling goes on
when an issue fails or skips.
"""

from typing import Any

from dagster import (
    AssetExecutionContext,
    AssetKey,
    AssetsDefinition,
    AssetSelection,
    MetadataValue,
    Output,
    RetryPolicy,
    RunRequest,
    ScheduleDefinition,
    ScheduleEvaluationContext,
    asset,
    define_asset_job,
    schedule,
)

from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.data.forecast_track_record import (
    compile_forecast_track_record,
    count_headline_pairs,
    track_record_cutoff,
    track_record_to_artifact,
    track_record_window,
)
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of, tick_run_request
from shiro_mlops.pipelines.schedules import HOURLY_ACTUAL_LOAD_ASSET
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO

# WHY-NOT(FORECAST_TRACK_RECORD_RETRY_POLICY): 彙整只讀資料庫並從頭重算，重試不會改變結果；短暫的資料庫中斷在數分鐘內重試，遠早於下一個 tick。
FORECAST_TRACK_RECORD_RETRY_POLICY = RetryPolicy(max_retries=2, delay=60)
# WHY-NOT(FORECAST_TRACK_RECORD_CRON): 排在逐時負載推算（:05）之後；提早到推算入庫之前，窗內最後一小時 E − 1h
# 還沒有實際負載，配對不到，公開的預報實績就晚一小時才反映它。
FORECAST_TRACK_RECORD_CRON = "25 * * * *"


def build_forecast_track_record_pipeline(
    task: TaskDefinition,
) -> tuple[AssetsDefinition, Any, ScheduleDefinition]:
    """The track-record asset, job and schedule of one opted-in task."""
    names = TaskPipelineNames(task.task_id)
    track_record_asset = _forecast_track_record_asset(names, task)
    track_record_job = define_asset_job(
        name=names.forecast_track_record_job,
        selection=AssetSelection.assets(names.forecast_track_record),
        description=f"Compile the {task.task_id} forecast track record; retries are safe because it recomputes",
        op_retry_policy=FORECAST_TRACK_RECORD_RETRY_POLICY,
    )
    return (
        track_record_asset,
        track_record_job,
        _forecast_track_record_schedule(names, track_record_job, task),
    )


def _forecast_track_record_asset(
    names: TaskPipelineNames, task: TaskDefinition
) -> AssetsDefinition:
    @asset(
        name=names.forecast_track_record,
        group_name=names.task_id,
        description=f"Compile the {task.task_id} forecast track record over the 30 days before the cutoff",
        required_resource_keys={TIME_SERIES_REPO},
        deps=[
            AssetKey(names.issued_forecast),
            AssetKey(HOURLY_ACTUAL_LOAD_ASSET),
        ],
    )
    def forecast_track_record(context: AssetExecutionContext) -> Output[dict[str, Any]]:
        """Recompile from scratch; with no issued forecast yet, the record has 0 accumulated days."""
        cutoff = track_record_cutoff(run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW))
        store = getattr(context.resources, TIME_SERIES_REPO).forecast_track_record_store
        pairs = store.fetch_pairs(task.task_id, track_record_window(cutoff), subject=task.subject)
        record = compile_forecast_track_record(cutoff, pairs)
        return Output(
            track_record_to_artifact(record),
            metadata={
                "cutoff": MetadataValue.text(record.cutoff.isoformat()),
                "accumulated_days": MetadataValue.int(record.accumulated_days),
                "window_pairs": MetadataValue.int(len(pairs)),
                "lead_24_pairs": MetadataValue.int(count_headline_pairs(pairs)),
            },
        )

    return forecast_track_record


def _forecast_track_record_schedule(
    names: TaskPipelineNames, job: Any, task: TaskDefinition
) -> ScheduleDefinition:
    @schedule(
        name=names.forecast_track_record_schedule,
        job=job,
        cron_schedule=FORECAST_TRACK_RECORD_CRON,
        execution_timezone=TAIWAN_TZ,
        description=f"Compile the {task.task_id} forecast track record at twenty-five minutes past each hour",
    )
    def forecast_track_record_schedule(context: ScheduleEvaluationContext) -> RunRequest:
        """The tick sets the cutoff; without one the run cuts off at the hour it was created."""
        return tick_run_request(context)

    return forecast_track_record_schedule
