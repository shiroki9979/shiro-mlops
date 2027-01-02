"""The raw-responses bucket as an object source; the only module here that imports the AWS SDK.

This module only lists and reads. The client ``object_source_from_settings`` builds signs with the
data layer user's own key (src/shiro_mlops/core/data_layer_s3.py), which allows no more than that on
this bucket; the backfill (src/shiro_mlops/raw_backfill/targets.py) passes in its operator's client.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from shiro_mlops.core.data_layer_s3 import data_layer_s3_client
from shiro_mlops.raw_import.object_sources import (
    ListedObject,
    ListingFailedError,
    LocalDirectory,
    MirroredSource,
    ObjectSource,
    OfflineMirror,
    ReadFailedError,
    StoredObject,
    object_prefix,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from shiro_mlops.core.config import Settings
    from shiro_mlops.raw_responses.sources import Source

# WHY-NOT(_CLIENT_CONFIG): botocore's defaults wait 60 seconds per connection and per read. A
# time-limited import checks its deadline between objects, so one hung request must end sooner.
_CLIENT_CONFIG = Config(
    connect_timeout=5, read_timeout=20, retries={"mode": "standard", "total_max_attempts": 3}
)


def object_source_from_settings(
    settings: Settings, *, directory: Path | None = None, offline: bool = False
) -> ObjectSource:
    """What this stack imports from; ``directory`` replaces ``settings.raw_responses_dir``.

    With a bucket: S3, read through the mirror. Without one: the local directory as the original.
    ``offline`` reads the mirror alone, whatever the bucket, and needs no key.

    Raises
    ------
    MissingDataLayerKeyError
        A bucket is set and the data layer user's key is not; the message names the variables.
    """
    local = settings.raw_responses_dir if directory is None else directory
    if offline:
        return OfflineMirror(local)
    if not settings.RAW_RESPONSES_S3_BUCKET:
        return LocalDirectory(local)
    original = S3Objects(
        data_layer_s3_client(settings, _CLIENT_CONFIG), settings.RAW_RESPONSES_S3_BUCKET
    )
    return MirroredSource(original, LocalDirectory(local))


class S3Objects:
    """The objects in ``bucket``, listed and read, never written."""

    offline = False

    def __init__(self, client: S3Client, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def list_objects(self, source: Source, after: str | None) -> Iterator[ListedObject]:
        """List the source's prefix from ``after`` on, page by page as the caller consumes it."""
        paginator = self._client.get_paginator("list_objects_v2")
        prefix = object_prefix(source)
        pages = (
            paginator.paginate(Bucket=self._bucket, Prefix=prefix)
            if after is None
            else paginator.paginate(Bucket=self._bucket, Prefix=prefix, StartAfter=after)
        )
        try:
            for page in pages:
                for entry in page.get("Contents", []):
                    yield ListedObject(entry["Key"], entry["ETag"].strip('"'), entry["Size"])
        except (BotoCoreError, ClientError) as error:
            raise ListingFailedError(f"ListObjectsV2 failed: {error_kind(error)}") from error

    def read(self, listed: ListedObject) -> StoredObject:
        """Download the object and its user metadata."""
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=listed.key)
            return StoredObject(response["Body"].read(), response["Metadata"])
        except (BotoCoreError, ClientError) as error:
            raise ReadFailedError(f"GetObject {listed.key} failed: {error_kind(error)}") from error


def error_kind(error: Exception) -> str:
    """The AWS error's code or the error's type alone: AWS's own text can name the account."""
    if isinstance(error, ClientError):
        return error.response.get("Error", {}).get("Code", "unknown error")
    return type(error).__name__
