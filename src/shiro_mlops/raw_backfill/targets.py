"""Where a backfill is uploaded: a bucket or a directory, asked what it holds and written once.

Writing is ``shiro_mlops.raw_responses``'s write-once destinations and listing is the import's
object sources; nothing here overwrites or deletes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from shiro_mlops.raw_import.object_sources import (
    CONTENT_SHA256_FIELD,
    LocalDirectory,
    ObjectSource,
    SourceUnreachableError,
)
from shiro_mlops.raw_import.s3 import S3Objects, error_kind
from shiro_mlops.raw_responses.destinations import (
    METADATA_SUFFIX,
    Destination,
    LocalDirectoryDestination,
)
from shiro_mlops.raw_responses.s3 import S3Destination
from shiro_mlops.raw_responses.sources import load_sources

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from shiro_mlops.raw_responses.objects import RawResponseObject


class TargetError(Exception):
    """The target could not be listed, read or written; the message names no account or key ID."""


@dataclass(frozen=True)
class Target:
    """A write-once destination and what it already holds.

    ``listing`` is ``None`` where there is nothing yet to list. ``metadata_of`` gives the metadata
    of the object at a key, empty when it has none.
    """

    destination: Destination
    listing: ObjectSource | None
    metadata_of: Callable[[str], Mapping[str, str]]

    def existing_keys(self) -> set[str]:
        """The key of every object of every source."""
        if self.listing is None:
            return set()
        try:
            return {
                listed.key
                for source in load_sources().values()
                for listed in self.listing.list_objects(source, None)
            }
        except SourceUnreachableError as error:
            raise TargetError(f"cannot list the target: {error}") from error

    def content_sha256(self, key: str) -> str | None:
        """The SHA-256 the metadata at ``key`` records, or ``None`` when it records none."""
        try:
            return self.metadata_of(key).get(CONTENT_SHA256_FIELD)
        except (BotoCoreError, ClientError, OSError) as error:
            raise TargetError(f"cannot read the metadata of {key}: {error_kind(error)}") from error

    def put(self, obj: RawResponseObject) -> None:
        """Write the object; a key already taken raises ``ObjectExistsError``."""
        try:
            self.destination.put(obj)
        except (BotoCoreError, ClientError, OSError) as error:
            raise TargetError(f"cannot write {obj.key}: {error_kind(error)}") from error


def directory_target(directory: Path) -> Target:
    """Objects as files under ``directory``, which the first write creates."""
    stored = LocalDirectory(directory)

    def metadata_of(key: str) -> Mapping[str, str]:
        found = stored.stored(key)
        if found is not None:
            return found.metadata
        leftover = directory / f"{key}{METADATA_SUFFIX}"
        if leftover.exists() and not (directory / key).exists():
            raise TargetError(
                f"cannot write {key}: its metadata file was left without the object; "
                f"remove {leftover} before running again"
            )
        raise FileNotFoundError(key)

    return Target(
        LocalDirectoryDestination(directory), stored if directory.exists() else None, metadata_of
    )


def s3_target(client: S3Client, bucket: str) -> Target:
    """Objects in ``bucket``."""
    return Target(
        S3Destination(client, bucket),
        S3Objects(client, bucket),
        lambda key: client.head_object(Bucket=bucket, Key=key)["Metadata"],
    )


# WHY-NOT(operator_s3_client): no key is passed in. The keys in Settings belong to the Forecast
# View's upload and to the data layer user, and neither may write raw responses; boto3's own chain
# finds the short-lived credentials of the person who runs this.
def operator_s3_client() -> S3Client:
    """A client with the credentials and region boto3 finds for the person running this."""
    return boto3.client("s3")
