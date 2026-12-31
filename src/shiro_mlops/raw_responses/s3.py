"""The S3 destination: conditional writes that refuse a key already taken."""

from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from shiro_mlops.raw_responses.destinations import ObjectExistsError
from shiro_mlops.raw_responses.objects import RawResponseObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

# WHY-NOT(_KEY_TAKEN_CODES): a conditional write racing another write to the same key gets
# 409, not 412; treating it as any other failure would hide that the key is taken.
_KEY_TAKEN_CODES = frozenset({"PreconditionFailed", "ConditionalRequestConflict"})


class S3Destination:
    """Objects in ``bucket`` at their key, metadata as S3 user metadata."""

    def __init__(self, client: "S3Client", bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def put(self, obj: RawResponseObject) -> None:
        """PutObject with ``If-None-Match: *``; a taken key raises ``ObjectExistsError``."""
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=obj.key,
                Body=obj.body,
                Metadata=obj.metadata.to_mapping(),
                ContentType="application/gzip",
                IfNoneMatch="*",
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in _KEY_TAKEN_CODES:
                raise ObjectExistsError(obj.key) from None
            raise
