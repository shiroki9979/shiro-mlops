"""Issued forecasts: one scheduled forecast per opted-in ML task per hour, kept as issued (ADR-0013).

The issue time is the schedule tick in Taiwan-local time and is the forecast's
``as_of``. It is never floored to the hour: load is filtered by its hourly
timestamp rather than by when it was stored, so an issue time earlier than the
data actually landed would break point-in-time. Only the run a tick launched
issues; the asset refuses any run without a scheduled tick, so a manual run or a
re-execution fails and writes nothing. For the same reason a scheduled run issues
only if its run record shows it started within ``MAX_ISSUE_START_DELAY`` of the
tick: a tick caught up after downtime, a run left queued, or a run with no
recorded start time fails naming the tick and writes nothing.

The task asset factory generates one asset, job and schedule per task whose
definition sets ``[downstream] issued_forecast``. The asset depends only on the
ingested inputs, never on ``{task}__model``: otherwise the tickless 00:00 training
job would select it downstream and issue a forecast.

What an issue does once it has an issue time, and the outcome it ends in, is in
src/shiro_mlops/pipelines/issuing.py; the asset only turns that outcome into a
materialization or a ``Failure``.
"""

from datetime import datetime, timedelta
from typing import Any, assert_never

from dagster import (
    AssetExecutionContext,
    AssetKey,
    AssetsDefinition,
    AssetSelection,
    Failure,
    MaterializeResult,
    MetadataValue,
    RunRequest,
    ScheduleDefinition,
    ScheduleEvaluationContext,
    SkipReason,
    asset,
    define_asset_job,
    schedule,
)

from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_task
from shiro_mlops.ml_tasks.gate import ISSUE_MINUTE
from shiro_mlops.ml_tasks.ingested_sources import sources_of_task
from shiro_mlops.ml_tasks.runner import TaskRuntime
from shiro_mlops.pipelines.execution_origin import (
    LateStartError,
    WithoutTick,
    run_as_of,
    scheduled_tick,
    tick_run_request,
)
from shiro_mlops.pipelines.issuing import (
    AlreadyIssued,
    ForecastUnavailable,
    Issued,
    ModelUnavailable,
    issue_forecast,
    issuing_decision,
)
from shiro_mlops.pipelines.run_start_import import import_before_reading, import_metadata
from shiro_mlops.pipelines.schedules import (
    CWA_FORECAST_ASSET,
    CWA_OBSERVATION_ASSET,
    HOURLY_ACTUAL_LOAD_ASSET,
)
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.task_pipelines import (
    MODEL_SHA256_METADATA,
    TIME_SERIES_REPO,
    platform_model_versions,
)
from shiro_mlops.raw_import.run_start import RunStartImport

MAX_ISSUE_START_DELAY = timedelta(minutes=30)
"""How long after its tick an issuing run may start and still issue at that tick.

Load is read by its hourly timestamp, not by when it was stored, so a run started late
would read rows stored after the tick as of it. The earliest such rows come 50 minutes
after the :15 tick, from the next hour's derived load at :05, then 55 minutes after it
from the station observations fetched at :10. Thirty minutes stays well clear of both,
while a run the daemon launches normally starts seconds after its tick.
"""
IMPORT_TIME_LIMIT = timedelta(minutes=5)
"""How long an issue may spend importing, from the start of the import: lock, retries and all.

It keeps the forecast ahead of the runs that read it, at :25 and :35.
"""


def build_issued_forecast_pipeline(
    task: TaskDefinition,
) -> tuple[AssetsDefinition, Any, ScheduleDefinition]:
    """The issuing asset, job and schedule of one opted-in task."""
    names = TaskPipelineNames(task.task_id)
    issuing_asset = _issued_forecast_asset(names, task)
    issuing_job = define_asset_job(
        name=names.issued_forecast_job,
        selection=AssetSelection.assets(names.issued_forecast),
        description=f"Issue the hourly {task.task_id} forecast; no retries keep as_of honest",
    )
    return issuing_asset, issuing_job, _issued_forecast_schedule(names, issuing_job, task)


def _issued_forecast_asset(names: TaskPipelineNames, task: TaskDefinition) -> AssetsDefinition:
    @asset(
        name=names.issued_forecast,
        group_name=names.task_id,
        description=f"Issue the scheduled {task.task_id} forecast and keep it as issued",
        required_resource_keys={TIME_SERIES_REPO},
        deps=[
            AssetKey(HOURLY_ACTUAL_LOAD_ASSET),
            AssetKey(CWA_OBSERVATION_ASSET),
            AssetKey(CWA_FORECAST_ASSET),
        ],
    )
    def issued_forecast(context: AssetExecutionContext) -> MaterializeResult[None]:
        """Issue once per tick; fail without writing when no forecast can be produced.

        An issue time already on record succeeds without writing, so a run retried
        after its commit never overwrites what was issued.
        """
        issued_at = _issue_time(context)
        repository = getattr(context.resources, TIME_SERIES_REPO)

        def import_first() -> RunStartImport | None:
            return import_before_reading(
                context,
                repository,
                reads=sources_of_task(deployed_task(task.task_id)),
                full_comparison_as_of=None,
                time_limit=IMPORT_TIME_LIMIT,
            )

        outcome = issue_forecast(
            issued_at,
            task_id=task.task_id,
            store=repository.issued_forecast_store,
            runtime=TaskRuntime.from_composition_root(repository),
            instance=context.instance,
            models=platform_model_versions(repository.engine),
            import_first=import_first,
        )
        about_the_run = {**_issued_at_metadata(issued_at), **import_metadata(outcome.imported)}
        match outcome:
            case Issued(forecast=forecast):
                return MaterializeResult(
                    metadata={
                        **about_the_run,
                        "already_issued": MetadataValue.bool(False),
                        "load_anchor": MetadataValue.text(forecast.load_anchor.isoformat()),
                        "status": MetadataValue.text(forecast.status.value),
                        MODEL_SHA256_METADATA: MetadataValue.text(forecast.model_sha256),
                        "steps": MetadataValue.int(len(forecast.steps)),
                    }
                )
            case AlreadyIssued():
                return MaterializeResult(
                    metadata={
                        **about_the_run,
                        "already_issued": MetadataValue.bool(True),
                    }
                )
            case ModelUnavailable(reason=reason) | ForecastUnavailable(reason=reason):
                raise Failure(description=reason, metadata=about_the_run)
            case _:
                assert_never(outcome)

    return issued_forecast


def _issue_time(context: AssetExecutionContext) -> datetime:
    """The tick, only in a run that started on time after it; a late run fails naming the tick."""
    try:
        return run_as_of(
            context, without_tick=WithoutTick.REFUSE, max_start_delay=MAX_ISSUE_START_DELAY
        )
    except LateStartError as late:
        raise Failure(description=str(late), metadata=_issued_at_metadata(late.tick)) from late


def _issued_at_metadata(issued_at: datetime) -> dict[str, MetadataValue]:
    """Every outcome of an issue, success or Failure, names the issue time it was for."""
    return {"issued_at": MetadataValue.text(issued_at.isoformat())}


def _issued_forecast_schedule(
    names: TaskPipelineNames, job: Any, task: TaskDefinition
) -> ScheduleDefinition:
    @schedule(
        name=names.issued_forecast_schedule,
        job=job,
        # 排在逐時負載推算（:05）與觀測擷取（:10）之後。
        cron_schedule=f"{ISSUE_MINUTE} * * * *",
        execution_timezone=TAIWAN_TZ,
        description=f"Issue the {task.task_id} forecast at fifteen minutes past each hour",
        required_resource_keys={TIME_SERIES_REPO},
    )
    def issued_forecast_schedule(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
        """Each tick is its own issue time; only the model the newest activation names issues."""
        models = platform_model_versions(getattr(context.resources, TIME_SERIES_REPO).engine)
        return issuing_decision(task.task_id, models).run_or_skip(_issue_request(context))

    return issued_forecast_schedule


def _issue_request(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
    if scheduled_tick(context) is None:
        return SkipReason("No scheduled tick to issue at; only scheduled ticks issue forecasts.")
    return tick_run_request(context)
