"""An offline stand-in for the backup bucket, holding clients to what the real one allows.

The bucket policy and the data-layer user's policy (infra/terraform/data/backups.tf) deny a
PutObject without If-None-Match, reads and deletes; a taken key answers 412.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

PAGE_SIZE = 2


def client_error(code: str, status: int, *, resends: int = 0) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": resends},
        },
        "PutObject",
    )


@dataclass
class FakeBackupBucket:
    """The S3 client calls a backup makes, over objects kept in memory in upload order."""

    name: str = "backup-test"
    objects: dict[str, bytes] = field(default_factory=dict)
    refusals: Mapping[str, ClientError] = field(default_factory=dict)
    """Errors to answer a put with, by the prefix of its key."""

    def put_object(self, **request: Any) -> dict[str, Any]:
        assert request["Bucket"] == self.name
        key, body = request["Key"], request["Body"]
        if request.get("IfNoneMatch") != "*":
            raise client_error("AccessDenied", 403)
        for prefix, error in self.refusals.items():
            if key.startswith(prefix):
                raise error
        if key in self.objects:
            raise client_error("PreconditionFailed", 412)
        self.objects[key] = body if isinstance(body, bytes) else body.read()
        return {}

    def get_paginator(self, operation: str) -> _ListPaginator:
        assert operation == "list_objects_v2"
        return _ListPaginator(self)

    def keys(self, prefix: str = "") -> list[str]:
        return [key for key in self.objects if key.startswith(prefix)]


@dataclass
class _ListPaginator:
    bucket: FakeBackupBucket

    def paginate(self, **request: str) -> Iterator[dict[str, Any]]:
        """Pages of ``PAGE_SIZE`` keys; an empty listing is one page without ``Contents``."""
        assert request["Bucket"] == self.bucket.name
        keys = sorted(self.bucket.keys(request["Prefix"]))
        if not keys:
            yield {"KeyCount": 0}
        for start in range(0, len(keys), PAGE_SIZE):
            page = keys[start : start + PAGE_SIZE]
            yield {"KeyCount": len(page), "Contents": [{"Key": key} for key in page]}
