"""The daily backup job (ADR-0021 §2.7) as the deployed definitions run it."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dagster import DagsterInstance, Definitions, RunRequest, SkipReason, build_schedule_context

from shiro_mlops.backup import DatabaseDumpError, DatabaseVersions, OnPremBackup
from shiro_mlops.core.config import settings
from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.on_prem_backup import (
    BACKUP_BUCKET_TAG,
    ON_PREM_BACKUP,
    ON_PREM_BACKUP_JOB,
    ON_PREM_BACKUP_SCHEDULE,
    on_prem_backup_job,
)
from tests.backup_fakes import FakeBackupBucket, backup_into, client_error

TICK = datetime(2027, 1, 3, 4, 45, tzinfo=ZoneInfo("Asia/Taipei"))


def _run(
    instance: DagsterInstance,
    backup: OnPremBackup | None,
    *,
    raise_on_error: bool = True,
):
    job = Definitions(
        jobs=[on_prem_backup_job], resources={ON_PREM_BACKUP: backup}
    ).resolve_job_def(ON_PREM_BACKUP_JOB)
    return job.execute_in_process(instance=instance, raise_on_error=raise_on_error)


def test_a_run_backs_up_and_records_the_bucket_it_backed_up_to(
    tmp_path: Path, dagster_instance: DagsterInstance
) -> None:
    bucket = FakeBackupBucket()

    result = _run(dagster_instance, backup_into(bucket, tmp_path))

    assert result.success
    assert len(bucket.keys("dumps/daily/")) == 2
    run = dagster_instance.get_run_by_id(result.run_id)
    assert run is not None
    assert run.tags[BACKUP_BUCKET_TAG] == bucket.name


def test_a_failed_dump_fails_the_run_and_uploads_nothing(
    tmp_path: Path, dagster_instance: DagsterInstance
) -> None:
    def failing(_target: Path) -> DatabaseVersions:
        raise DatabaseDumpError("connection refused")

    bucket = FakeBackupBucket()

    result = _run(
        dagster_instance, backup_into(bucket, tmp_path, dump=failing), raise_on_error=False
    )

    assert not result.success
    assert bucket.objects == {}


@pytest.mark.parametrize("prefix", ["dumps/", "files/"])
def test_a_failed_upload_fails_the_run(
    tmp_path: Path, dagster_instance: DagsterInstance, prefix: str
) -> None:
    model = tmp_path / "models" / "task" / "abc" / "model.txt"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"trees")
    bucket = FakeBackupBucket(refusals={prefix: client_error("AccessDenied", 403)})

    result = _run(dagster_instance, backup_into(bucket, tmp_path), raise_on_error=False)

    assert not result.success


def test_a_run_without_a_bucket_succeeds_and_does_not_look_like_a_backup(
    dagster_instance: DagsterInstance,
) -> None:
    result = _run(dagster_instance, None)

    assert result.success
    run = dagster_instance.get_run_by_id(result.run_id)
    assert run is not None
    assert BACKUP_BUCKET_TAG not in run.tags


def test_the_deployed_job_fails_when_a_bucket_is_set_without_its_key(
    dagster_instance: DagsterInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "BACKUP_S3_BUCKET", "backup-test")
    monkeypatch.setattr(settings, "AWS_ACCESS_KEY_ID", "AKIAFORECASTVIEW")
    job = defs.resolve_job_def(ON_PREM_BACKUP_JOB)

    with pytest.raises(Exception) as raised:
        job.execute_in_process(instance=dagster_instance)

    assert isinstance(raised.value.__cause__, MissingDataLayerKeyError)
    assert "DATA_AWS_ACCESS_KEY_ID" in str(raised.value.__cause__)


def _tick():
    schedule = defs.resolve_schedule_def(ON_PREM_BACKUP_SCHEDULE)
    with build_schedule_context(scheduled_execution_time=TICK) as context:
        return schedule(context)


def test_the_backup_is_scheduled_daily_in_taiwan_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BACKUP_S3_BUCKET", "backup-test")
    schedule = defs.resolve_schedule_def(ON_PREM_BACKUP_SCHEDULE)

    assert schedule.job_name == ON_PREM_BACKUP_JOB
    assert schedule.execution_timezone == "Asia/Taipei"
    assert schedule.cron_schedule == "45 4 * * *"
    assert isinstance(_tick(), RunRequest)


def test_the_schedule_starts_no_run_without_a_bucket() -> None:
    skipped = _tick()

    assert isinstance(skipped, SkipReason)
    assert "BACKUP_S3_BUCKET" in (skipped.skip_message or "")
