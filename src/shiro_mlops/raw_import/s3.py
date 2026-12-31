"""The raw-responses bucket as an object source; the only module here that imports the AWS SDK.

The client is always built with the data layer user's own key. That user can list and read the
raw responses and nothing more, and this module only asks for those two operations.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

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


class MissingDataLayerKeyError(ValueError):
    """``RAW_RESPONSES_S3_BUCKET`` is set without the data layer user's key."""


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
    original = S3Objects(data_layer_s3_client(settings), settings.RAW_RESPONSES_S3_BUCKET)
    return MirroredSource(original, LocalDirectory(local))


def data_layer_s3_client(settings: Settings) -> S3Client:
    """An S3 client signing with the data layer user's key, never with any other credential."""
    key_id = settings.DATA_AWS_ACCESS_KEY_ID
    secret = settings.DATA_AWS_SECRET_ACCESS_KEY.get_secret_value()
    missing = [
        name
        for name, value in (
            ("DATA_AWS_ACCESS_KEY_ID", key_id),
            ("DATA_AWS_SECRET_ACCESS_KEY", secret),
        )
        if not value
    ]
    # WHY-NOT(missing): an empty key must not reach boto3 as None. boto3 would then fall back to
    # its default chain and sign with AWS_ACCESS_KEY_ID, the Forecast View's upload key.
    if missing:
        raise MissingDataLayerKeyError(
            f"RAW_RESPONSES_S3_BUCKET is set but {' and '.join(missing)} is empty; "
            "set the data layer user's access key"
        )
    return boto3.client(
        "s3",
        region_name=settings.AWS_DEFAULT_REGION,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret,
        config=_CLIENT_CONFIG,
    )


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
            raise ListingFailedError(f"ListObjectsV2 {_failure(error)}") from error

    def read(self, listed: ListedObject) -> StoredObject:
        """Download the object and its user metadata."""
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=listed.key)
            return StoredObject(response["Body"].read(), response["Metadata"])
        except (BotoCoreError, ClientError) as error:
            raise ReadFailedError(f"GetObject {listed.key} {_failure(error)}") from error


def _failure(error: BotoCoreError | ClientError) -> str:
    """The error's code or kind alone: AWS's own text can name the account and the user."""
    if isinstance(error, ClientError):
        return f"failed: {error.response.get('Error', {}).get('Code', 'unknown error')}"
    return f"failed: {type(error).__name__}"
