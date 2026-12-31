"""The backup of what only the on-prem host holds (ADR-0021 §2.7): the database and the model files.

One backup dumps the whole database, stores the dump, then uploads the stored models,
hand-off packages and data freezes the bucket does not hold yet. In that order every model
a dumped record names is in the backup. The host's key can list and create objects, never
read, overwrite or delete them, so every write is conditional on its key being free. Object
keys are in docs/reference/data-contracts.md §8.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, BinaryIO

from botocore.exceptions import ClientError
from sqlalchemy import text

from shiro_mlops.core.data_layer_s3 import data_layer_s3_client
from shiro_mlops.core.database import get_timescale_engine
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.freeze import FREEZES_SUBDIR
from shiro_mlops.raw_responses.s3 import written_by_an_earlier_send

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from shiro_mlops.core.config import Settings

DAILY_PREFIX = "dumps/daily/"
MONTHLY_PREFIX = "dumps/monthly/"
FILES_PREFIX = "files/"
DUMP_SUFFIX = ".dump"
VERSIONS_SUFFIX = ".json"


class DatabaseDumpError(RuntimeError):
    """``pg_dump`` failed, so there is no dump to store."""


class BackupKeyTakenError(RuntimeError):
    """A dump's key already holds another object; dump keys are never reused."""


@dataclass(frozen=True)
class DatabaseVersions:
    """The server versions a restore needs, stored beside each dump."""

    postgresql: str
    timescaledb: str


DumpDatabase = Callable[[Path], DatabaseVersions]
"""Write a dump of the whole database to the path and say which versions it came from."""


@dataclass(frozen=True)
class BackupReport:
    """What one backup stored; ``monthly_dump_key`` is ``None`` when the month already had a dump."""

    dump_key: str
    dump_bytes: int
    monthly_dump_key: str | None
    uploaded_files: int

    def summary(self) -> str:
        monthly = self.monthly_dump_key or "already kept this month"
        return (
            f"stored {self.dump_key} ({self.dump_bytes} bytes); monthly dump: {monthly}; "
            f"uploaded {self.uploaded_files} new file(s)"
        )


class OnPremBackup:
    """Back up the settings' ``DATA_DIR`` and database into ``bucket``."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: S3Client,
        dump_database: DumpDatabase,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        self.bucket = settings.BACKUP_S3_BUCKET
        self._data_dir = settings.DATA_DIR
        self._directories = (
            settings.models_dir,
            settings.handoffs_dir,
            settings.DATA_DIR / FREEZES_SUBDIR,
        )
        self._client = client
        self._dump_database = dump_database
        self._clock = clock

    @classmethod
    def from_settings(cls, settings: Settings) -> OnPremBackup | None:
        """``None`` without a bucket; ``MissingDataLayerKeyError`` with a bucket but no key."""
        if not settings.BACKUP_S3_BUCKET:
            return None
        return cls(
            settings,
            client=data_layer_s3_client(settings),
            dump_database=partial(dump_timescale_database, settings),
        )

    def run(self) -> BackupReport:
        """Dump the database, store the dump, then upload the missing files; any failure raises."""
        started_at = self._clock()
        with TemporaryDirectory(prefix="shiro-backup-") as scratch:
            dump = Path(scratch) / "database.dump"
            versions = self._dump_database(dump)
            dump_bytes = dump.stat().st_size
            dump_key = self._store_dump(DAILY_PREFIX, started_at, dump, versions)
            monthly_dump_key = (
                None
                if self._has_monthly_dump(started_at)
                else self._store_dump(MONTHLY_PREFIX, started_at, dump, versions)
            )
        return BackupReport(
            dump_key=dump_key,
            dump_bytes=dump_bytes,
            monthly_dump_key=monthly_dump_key,
            uploaded_files=self._upload_missing_files(),
        )

    def _has_monthly_dump(self, started_at: datetime) -> bool:
        month = self._stored_keys(f"{MONTHLY_PREFIX}{started_at:%Y-%m}-")
        return any(key.endswith(DUMP_SUFFIX) for key in month)

    def _store_dump(
        self, prefix: str, started_at: datetime, dump: Path, versions: DatabaseVersions
    ) -> str:
        """The versions go first, so a dump in the bucket always has them beside it."""
        stem = f"{prefix}{started_at:%Y-%m-%dT%H%M%S}"
        self._create_dump_object(stem + VERSIONS_SUFFIX, json.dumps(asdict(versions)).encode())
        with dump.open("rb") as body:
            self._create_dump_object(stem + DUMP_SUFFIX, body)
        return stem + DUMP_SUFFIX

    def _create_dump_object(self, key: str, body: bytes | BinaryIO) -> None:
        if not self._create_object(key, body):
            raise BackupKeyTakenError(f"{key} is already in the backup bucket")

    def _upload_missing_files(self) -> int:
        stored = self._stored_keys(FILES_PREFIX)
        uploaded = 0
        for path in self._local_files():
            key = FILES_PREFIX + path.relative_to(self._data_dir).as_posix()
            if key in stored:
                continue
            with path.open("rb") as body:
                uploaded += self._create_object(key, body)
        return uploaded

    def _local_files(self) -> Iterator[Path]:
        """Every finished file of the stored models, hand-off packages and data freezes.

        Lock files, staging directories and unfinished freezes are the dot-names directly in
        these directories. A dot-name deeper down belongs to a stored model and to its hash.
        """
        for directory in self._directories:
            for path in sorted(directory.rglob("*")):
                top = path.relative_to(directory).parts[0]
                if path.is_file() and not top.startswith("."):
                    yield path

    def _stored_keys(self, prefix: str) -> set[str]:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        )
        return {item["Key"] for page in pages for item in page.get("Contents", ())}

    def _create_object(self, key: str, body: bytes | BinaryIO) -> bool:
        """Create the object unless its key is taken; whether this call created it."""
        try:
            self._client.put_object(Bucket=self.bucket, Key=key, Body=body, IfNoneMatch="*")
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "PreconditionFailed":
                raise
            return written_by_an_earlier_send(error)
        return True


def dump_timescale_database(settings: Settings, target: Path) -> DatabaseVersions:
    """Dump the whole configured database to ``target`` with ``pg_dump`` and read its versions.

    Neither initializes nor migrates the schema, so a backup can be taken before a migration.
    """
    engine = get_timescale_engine(settings.timescale_uri)
    try:
        with engine.connect() as connection:
            versions = DatabaseVersions(
                postgresql=connection.execute(text("SHOW server_version")).scalar_one(),
                timescaledb=connection.execute(
                    text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
                ).scalar_one(),
            )
    finally:
        engine.dispose()
    run_pg_dump(settings, target)
    return versions


def run_pg_dump(settings: Settings, target: Path) -> None:
    """Write a custom-format dump of the whole database; raise ``DatabaseDumpError`` on failure."""
    # WHY-NOT(command): no --table; TimescaleDB cannot fully restore a hypertable dumped that way.
    command = [
        "pg_dump",
        "--format=custom",
        "--no-password",
        f"--file={target}",
        f"--host={settings.TIMESCALE_HOST}",
        f"--port={settings.TIMESCALE_PORT}",
        f"--username={settings.TIMESCALE_USER}",
        f"--dbname={settings.TIMESCALE_DB}",
    ]
    environment = {**os.environ, "PGPASSWORD": settings.TIMESCALE_PASSWORD}
    finished = subprocess.run(command, env=environment, capture_output=True, text=True)
    if finished.returncode != 0:
        raise DatabaseDumpError(
            f"pg_dump exited with {finished.returncode}: {finished.stderr.strip()}"
        )
