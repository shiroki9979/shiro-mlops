"""The daily ``platform_model_cleanup_job``: remove the platform models retention no longer keeps.

For every deployed ML task it reads ``serving/<task_id>.toml`` again and runs
``shiro_mlops.tasks.retention.clean_platform_models`` (ADR-0020 §2.6). A delisted task
is not deployed, so its stored models stay with its records. An invalid desired-state
file fails the run before anything is removed. Retention is counted to the run's
as_of: the tick, or the run's creation time without one (``execution_origin``).
Removing is idempotent, so a retry or a manual run is safe.
"""

from dagster import (
    OpExecutionContext,
    RunRequest,
    ScheduleEvaluationContext,
    job,
    op,
    schedule,
)

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of, tick_run_request
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO, platform_model_store
from shiro_mlops.tasks.deployed import deployed_tasks
from shiro_mlops.tasks.retention import TaskRetention, clean_platform_models
from shiro_mlops.tasks.serving_state import load_serving_state

# SYNC(src/shiro_mlops/pipelines/smoke_check.py, docs/reference/dagster-schedules.md): job、排程名稱與
# cron 由 smoke_check.PLATFORM_MODEL_CLEANUP_SCHEDULES 重述，連同文件第 13 項一起修改
PLATFORM_MODEL_CLEANUP_JOB = "platform_model_cleanup_job"
PLATFORM_MODEL_CLEANUP_SCHEDULE = "platform_model_cleanup_schedule"


@op(
    required_resource_keys={TIME_SERIES_REPO},
    description="Remove each ML task's stored platform models that retention no longer keeps",
)
def clean_platform_models_op(context: OpExecutionContext) -> None:
    engine = getattr(context.resources, TIME_SERIES_REPO).engine
    models = platform_model_store(engine)
    verdicts = GateVerdictStore(engine)
    tasks = deployed_tasks()
    desired = {task_id: load_serving_state(settings.serving_dir, task_id) for task_id in tasks}
    now = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
    for task_id in sorted(tasks):
        cleanup = clean_platform_models(
            TaskRetention(task_id, models, verdicts, desired[task_id]), now=now
        )
        context.log.info(cleanup.summary())


@job(
    name=PLATFORM_MODEL_CLEANUP_JOB,
    description="Remove platform models that stopped serving 30 days ago or never served",
)
def platform_model_cleanup_job() -> None:
    clean_platform_models_op()


@schedule(
    name=PLATFORM_MODEL_CLEANUP_SCHEDULE,
    job=platform_model_cleanup_job,
    # WHY-NOT(cron_schedule): 不排在整點或 00:00–01:00 各任務的訓練時段；兩者以鎖檔互斥，錯開只是少等。
    cron_schedule="50 3 * * *",
    execution_timezone=TAIWAN_TZ,
    description="Remove the platform models retention no longer keeps, daily at 03:50",
)
def platform_model_cleanup_schedule(context: ScheduleEvaluationContext) -> RunRequest:
    """The tick is the cleanup's now; without one the run counts from when it was created."""
    return tick_run_request(context)
