"""The daily ``on_prem_backup_job``: back up what only this host holds to S3 (ADR-0021 §2.7).

A successful run of this job is a successful backup; the smoke check and ``make backup``
rely on that. The one exception is a run in a stack without a backup bucket, which backs up
nothing and succeeds: only a run that had a bucket carries ``BACKUP_BUCKET_TAG``. A failed
step fails the run, and the next run takes a new dump, so running it again is always safe.
On the host a successful backup also sends a success signal, last and without failing the run.
"""

from dagster import (
    OpExecutionContext,
    RunRequest,
    ScheduleEvaluationContext,
    SkipReason,
    job,
    op,
    schedule,
)

from shiro_mlops.backup import OnPremBackup
from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.core.success_signals import SuccessSignal, send_success_signal
from shiro_mlops.pipelines.execution_origin import tick_run_key

# SYNC(src/shiro_mlops/pipelines/smoke_check.py, docs/reference/dagster-schedules.md): job、排程名稱與
# cron 由 smoke_check.ON_PREM_BACKUP_SCHEDULES 重述，連同文件第 14 項一起修改
ON_PREM_BACKUP_JOB = "on_prem_backup_job"
ON_PREM_BACKUP_SCHEDULE = "on_prem_backup_schedule"
ON_PREM_BACKUP = "on_prem_backup"
BACKUP_BUCKET_TAG = "shiro_mlops/backup_bucket"
NOT_CONFIGURED = "BACKUP_S3_BUCKET is not set, so this stack is not backed up"


@op(
    required_resource_keys={ON_PREM_BACKUP},
    description="Dump the database and upload it with the model files the backup bucket lacks",
)
def back_up_on_prem_data(context: OpExecutionContext) -> None:
    backup: OnPremBackup | None = getattr(context.resources, ON_PREM_BACKUP)
    if backup is None:
        context.log.info(NOT_CONFIGURED)
        return
    context.instance.add_run_tags(context.run_id, {BACKUP_BUCKET_TAG: backup.bucket})
    context.log.info(backup.run().summary())
    send_success_signal(settings, SuccessSignal.BACKUP)


@job(
    name=ON_PREM_BACKUP_JOB,
    description="Back up the database, models, hand-off packages and data freezes to S3",
)
def on_prem_backup_job() -> None:
    back_up_on_prem_data()


@schedule(
    name=ON_PREM_BACKUP_SCHEDULE,
    job=on_prem_backup_job,
    # WHY-NOT(cron_schedule): 不排在整點、00:00–01:00 的訓練時段或其他排程的分鐘；排在 03:50 的平台模型
    # 清理之後，才不會上傳到一半時模型目錄被刪而失敗。
    cron_schedule="45 4 * * *",
    execution_timezone=TAIWAN_TZ,
    description="Back up the on-prem data to S3, daily at 04:45",
)
def on_prem_backup_schedule(context: ScheduleEvaluationContext) -> RunRequest | SkipReason:
    """The tick only deduplicates runs: a dump holds the data of the moment it was taken."""
    if not settings.BACKUP_S3_BUCKET:
        return SkipReason(NOT_CONFIGURED)
    return RunRequest(run_key=tick_run_key(context))
