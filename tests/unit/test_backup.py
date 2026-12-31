"""One backup of the on-prem data (ADR-0021 §2.7): the database dump first, then the files.

Object keys follow docs/reference/data-contracts.md §8.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from botocore.exceptions import ClientError

from shiro_mlops.backup import (
    BackupKeyTakenError,
    DatabaseDumpError,
    DatabaseVersions,
    OnPremBackup,
    run_pg_dump,
)
from shiro_mlops.core.config import Settings
from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError
from tests.backup_fakes import FakeBackupBucket, client_error

NOW = datetime(2027, 1, 3, 4, 45)
VERSIONS = DatabaseVersions(postgresql="15.17", timescaledb="2.28.3")


def _dump(target: Path) -> DatabaseVersions:
    target.write_bytes(b"PGDMP")
    return VERSIONS


def _settings(data_dir: Path, bucket: FakeBackupBucket) -> Settings:
    return Settings(_env_file=None, DATA_DIR=data_dir, BACKUP_S3_BUCKET=bucket.name)


def _backup(
    data_dir: Path,
    bucket: FakeBackupBucket,
    *,
    dump: Callable[[Path], DatabaseVersions] = _dump,
    now: datetime = NOW,
) -> OnPremBackup:
    return OnPremBackup(
        _settings(data_dir, bucket), client=bucket, dump_database=dump, clock=lambda: now
    )


def _write(path: Path, content: bytes = b"content") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


@pytest.fixture
def bucket() -> FakeBackupBucket:
    return FakeBackupBucket()


def test_the_dump_is_stored_with_its_versions_before_the_files(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    _write(tmp_path / "models" / "task" / "abc" / "model.txt", b"trees")
    _write(tmp_path / "handoffs" / "task" / "def" / "native" / "model.txt", b"handed off")
    _write(tmp_path / "lab" / "freezes" / "2027-01-01T03:00:00.sqlite", b"frozen")

    _backup(tmp_path, bucket).run()

    assert bucket.objects["dumps/daily/2027-01-03T044500.dump"] == b"PGDMP"
    assert json.loads(bucket.objects["dumps/daily/2027-01-03T044500.json"]) == {
        "postgresql": "15.17",
        "timescaledb": "2.28.3",
    }
    assert {key: bucket.objects[key] for key in bucket.keys("files/")} == {
        "files/models/task/abc/model.txt": b"trees",
        "files/handoffs/task/def/native/model.txt": b"handed off",
        "files/lab/freezes/2027-01-01T03:00:00.sqlite": b"frozen",
    }
    kinds = [key.split("/")[0] for key in bucket.objects]
    assert kinds == sorted(kinds), "every dump object comes before the first file"


def test_files_the_bucket_holds_are_not_uploaded_again(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """The bucket lists in pages, so the check must read past the first."""
    for name in ("a", "b", "c", "d", "e"):
        _write(tmp_path / "models" / "task" / name / "model.txt")
    _backup(tmp_path, bucket).run()
    _write(tmp_path / "models" / "task" / "new" / "model.txt")
    held = set(bucket.keys("files/"))
    bucket.refusals = dict.fromkeys(held, client_error("InternalError", 500))

    result = _backup(tmp_path, bucket, now=NOW + timedelta(days=1)).run()

    assert set(bucket.keys("files/")) - held == {"files/models/task/new/model.txt"}
    assert result.uploaded_files == 1


def test_a_file_another_backup_uploads_meanwhile_counts_as_backed_up(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """Listed as missing, taken when the put arrives: S3 answers 412."""
    _write(tmp_path / "models" / "task" / "a" / "model.txt")
    _write(tmp_path / "models" / "task" / "b" / "model.txt")
    bucket.refusals = {"files/models/task/a/": client_error("PreconditionFailed", 412)}

    result = _backup(tmp_path, bucket).run()

    assert bucket.keys("files/") == ["files/models/task/b/model.txt"]
    assert result.uploaded_files == 1


def test_locks_staging_directories_and_unfinished_freezes_are_not_uploaded(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """A dotfile inside a stored model is part of its hash, so it is kept."""
    models, freezes = tmp_path / "models", tmp_path / "lab" / "freezes"
    _write(models / ".task.lock")
    _write(models / ".task.staging-0123" / "model.txt")
    _write(models / ".task.adopting" / "model.txt")
    _write(tmp_path / "handoffs" / ".task.staging-0123" / "model.txt")
    _write(freezes / ".freeze-x1.partial")
    _write(freezes / ".freeze-x1.json.partial")
    _write(models / "task" / "abc" / ".note")

    _backup(tmp_path, bucket).run()

    assert bucket.keys("files/") == ["files/models/task/abc/.note"]


def test_a_failed_dump_uploads_nothing(tmp_path: Path, bucket: FakeBackupBucket) -> None:
    _write(tmp_path / "models" / "task" / "abc" / "model.txt")

    def failing(target: Path) -> DatabaseVersions:
        target.write_bytes(b"half a dump")
        raise DatabaseDumpError("connection refused")

    with pytest.raises(DatabaseDumpError, match="connection refused"):
        _backup(tmp_path, bucket, dump=failing).run()

    assert bucket.objects == {}


@pytest.mark.parametrize("prefix", ["dumps/daily/", "dumps/monthly/"])
def test_a_dump_that_cannot_be_stored_stops_the_backup_before_the_files(
    tmp_path: Path, bucket: FakeBackupBucket, prefix: str
) -> None:
    _write(tmp_path / "models" / "task" / "abc" / "model.txt")
    bucket.refusals = {prefix: client_error("InternalError", 500)}

    with pytest.raises(ClientError, match="InternalError"):
        _backup(tmp_path, bucket).run()

    assert bucket.keys("files/") == []


@pytest.mark.parametrize(
    "refusal",
    [client_error("AccessDenied", 403), client_error("ConditionalRequestConflict", 409)],
    ids=["denied", "conflict"],
)
def test_a_file_that_cannot_be_stored_fails_the_backup(
    tmp_path: Path, bucket: FakeBackupBucket, refusal: ClientError
) -> None:
    """409 means the other write may still fail, so the file is not known to be there."""
    _write(tmp_path / "models" / "task" / "abc" / "model.txt")
    bucket.refusals = {"files/": refusal}

    with pytest.raises(ClientError):
        _backup(tmp_path, bucket).run()


def test_a_dump_key_already_taken_fails_the_backup(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """Unlike a file, a taken dump key holds some other dump."""
    _backup(tmp_path, bucket).run()

    with pytest.raises(BackupKeyTakenError, match="dumps/daily/2027-01-03T044500"):
        _backup(tmp_path, bucket).run()


def test_a_dump_whose_first_send_succeeded_unheard_is_stored(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """botocore resent the put, and the object that refuses it is this backup's own."""
    bucket.refusals = {"dumps/daily/": client_error("PreconditionFailed", 412, resends=1)}

    result = _backup(tmp_path, bucket).run()

    assert result.dump_key == "dumps/daily/2027-01-03T044500.dump"


def test_the_first_dump_of_a_month_is_also_kept_as_the_monthly_one(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    for day in (30, 31):
        _backup(tmp_path, bucket, now=datetime(2027, 1, day, 4, 45)).run()
    _backup(tmp_path, bucket, now=datetime(2027, 2, 1, 4, 45)).run()

    assert bucket.keys("dumps/monthly/") == [
        "dumps/monthly/2027-01-30T044500.json",
        "dumps/monthly/2027-01-30T044500.dump",
        "dumps/monthly/2027-02-01T044500.json",
        "dumps/monthly/2027-02-01T044500.dump",
    ]
    assert bucket.objects["dumps/monthly/2027-01-30T044500.dump"] == b"PGDMP"


def test_a_month_whose_monthly_dump_failed_midway_gets_one_from_the_next_backup(
    tmp_path: Path, bucket: FakeBackupBucket
) -> None:
    """The versions object alone is no monthly dump."""
    bucket.refusals = {"dumps/monthly/2027-01-03T044500.dump": client_error("InternalError", 500)}
    with pytest.raises(ClientError):
        _backup(tmp_path, bucket).run()

    _backup(tmp_path, bucket, now=NOW + timedelta(days=1)).run()

    assert "dumps/monthly/2027-01-04T044500.dump" in bucket.objects


def test_the_month_is_the_one_in_taiwan(tmp_path: Path, bucket: FakeBackupBucket, mocker) -> None:
    """2027-01-31 20:45 UTC is already February in Taiwan; the default clock decides."""
    real_now = pd.Timestamp.now
    instant = pd.Timestamp("2027-01-31T20:45:00Z")
    mocker.patch.object(
        pd.Timestamp, "now", lambda tz=None: instant.tz_convert(tz) if tz else real_now()
    )

    OnPremBackup(_settings(tmp_path, bucket), client=bucket, dump_database=_dump).run()

    assert "dumps/monthly/2027-02-01T044500.dump" in bucket.objects


def test_without_a_bucket_there_is_no_backup_and_no_key_is_needed() -> None:
    assert OnPremBackup.from_settings(Settings(_env_file=None)) is None


def test_with_a_bucket_but_no_data_layer_key_the_backup_cannot_be_built() -> None:
    settings = Settings(
        _env_file=None,
        BACKUP_S3_BUCKET="backup-test",
        AWS_ACCESS_KEY_ID="AKIAFORECASTVIEW",
        AWS_SECRET_ACCESS_KEY="forecast-view-secret",
    )

    with pytest.raises(MissingDataLayerKeyError, match="DATA_AWS_ACCESS_KEY_ID"):
        OnPremBackup.from_settings(settings)


def _install_pg_dump(directory: Path, script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    program = directory / "pg_dump"
    program.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")


def test_the_whole_database_is_dumped_without_the_password_on_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every user of the host can read a process's arguments."""
    _install_pg_dump(
        tmp_path,
        f'echo "$@" > {tmp_path}/arguments; echo "$PGPASSWORD" > {tmp_path}/pw',
        monkeypatch,
    )
    settings = Settings(
        _env_file=None,
        TIMESCALE_HOST="postgres",
        TIMESCALE_PORT=5433,
        TIMESCALE_DB="series",
        TIMESCALE_USER="owner",
        TIMESCALE_PASSWORD="p@ss",
    )

    run_pg_dump(settings, tmp_path / "database.dump")

    arguments = (tmp_path / "arguments").read_text(encoding="utf-8").split()
    assert {
        "--format=custom",
        f"--file={tmp_path / 'database.dump'}",
        "--host=postgres",
        "--port=5433",
        "--username=owner",
        "--dbname=series",
    } <= set(arguments)
    assert not [a for a in arguments if a.startswith(("--table", "-t")) or "p@ss" in a]
    assert (tmp_path / "pw").read_text(encoding="utf-8").strip() == "p@ss"


def test_a_failing_pg_dump_raises_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_pg_dump(tmp_path, "echo 'server version mismatch' >&2; exit 1", monkeypatch)

    with pytest.raises(DatabaseDumpError, match="exited with 1: server version mismatch"):
        run_pg_dump(Settings(_env_file=None), tmp_path / "database.dump")
