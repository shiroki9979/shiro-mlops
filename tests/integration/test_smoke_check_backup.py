"""The smoke check tells a recent backup, a stale or missing one, and no configuration apart."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from dagster import DagsterInstance, Definitions

from shiro_mlops.backup import DatabaseVersions, OnPremBackup
from shiro_mlops.core.config import Settings, settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.on_prem_backup import (
    ON_PREM_BACKUP,
    ON_PREM_BACKUP_JOB,
    on_prem_backup_job,
)
from shiro_mlops.pipelines.smoke_check import (
    BACKUP_CHECK,
    CheckResult,
    CheckStatus,
    Deployment,
    check_backup,
    exit_code,
    run_smoke_check,
)
from tests.backup_fakes import FakeBackupBucket, client_error

BUCKET = "backup-test"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BACKUP_S3_BUCKET", BUCKET)


def _dump(target: Path) -> DatabaseVersions:
    target.write_bytes(b"PGDMP")
    return DatabaseVersions(postgresql="15.17", timescaledb="2.28.3")


def _run_backup(instance: DagsterInstance, data_dir: Path, bucket: FakeBackupBucket | None) -> None:
    backup = bucket and OnPremBackup(
        Settings(_env_file=None, DATA_DIR=data_dir, BACKUP_S3_BUCKET=bucket.name),
        client=bucket,
        dump_database=_dump,
    )
    Definitions(jobs=[on_prem_backup_job], resources={ON_PREM_BACKUP: backup}).resolve_job_def(
        ON_PREM_BACKUP_JOB
    ).execute_in_process(instance=instance, raise_on_error=False)


def _check(
    instance: DagsterInstance, repo: TimeSeriesRepository, *, hours_later: float = 0
) -> CheckResult:
    now = taiwan_now().to_pydatetime() + timedelta(hours=hours_later)
    return check_backup(Deployment(defs, repo, instance, now))


def test_without_a_bucket_the_check_says_so_and_fails_nothing(
    dagster_instance: DagsterInstance, test_repo: TimeSeriesRepository
) -> None:
    result = _check(dagster_instance, test_repo)

    assert "not configured" in result.detail
    assert exit_code([result], require_ready=True) == 0


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize(
    ("hours_later", "status"), [(47.9, CheckStatus.PASS), (48.1, CheckStatus.FAIL)]
)
def test_the_last_backup_may_be_48_hours_old(
    dagster_instance: DagsterInstance,
    test_repo: TimeSeriesRepository,
    tmp_path: Path,
    hours_later: float,
    status: CheckStatus,
) -> None:
    _run_backup(dagster_instance, tmp_path, FakeBackupBucket(BUCKET))

    assert _check(dagster_instance, test_repo, hours_later=hours_later).status is status


@pytest.mark.usefixtures("configured")
def test_a_host_never_backed_up_fails(
    dagster_instance: DagsterInstance, test_repo: TimeSeriesRepository
) -> None:
    result = _check(dagster_instance, test_repo)

    assert result.status is CheckStatus.FAIL
    assert "no successful backup" in result.detail


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize(
    "bucket",
    [
        None,
        FakeBackupBucket("another-bucket"),
        FakeBackupBucket(BUCKET, refusals={"dumps/": client_error("AccessDenied", 403)}),
    ],
    ids=["run-before-a-bucket-was-set", "backup-in-another-bucket", "failed-run"],
)
def test_a_run_that_left_nothing_in_this_bucket_is_no_backup(
    dagster_instance: DagsterInstance,
    test_repo: TimeSeriesRepository,
    tmp_path: Path,
    bucket: FakeBackupBucket | None,
) -> None:
    _run_backup(dagster_instance, tmp_path, bucket)

    assert _check(dagster_instance, test_repo).status is CheckStatus.FAIL


@pytest.mark.usefixtures("isolated_models_dir")
def test_the_whole_smoke_check_reports_the_backup(
    dagster_instance: DagsterInstance, test_repo: TimeSeriesRepository
) -> None:
    now = taiwan_now().to_pydatetime()

    results = run_smoke_check(Deployment(defs, test_repo, dagster_instance, now))

    assert BACKUP_CHECK in [result.name for result in results]
