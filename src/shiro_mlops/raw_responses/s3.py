"""The S3 destination: conditional writes that refuse a key already taken."""

import logging
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from shiro_mlops.raw_responses.destinations import ObjectExistsError
from shiro_mlops.raw_responses.objects import RawResponseObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)

# WHY-NOT(_KEY_TAKEN_CODES): a conditional write racing another write to the same key gets
# 409, not 412; treating it as any other failure would hide that the key is taken.
_KEY_TAKEN_CODES = frozenset({"PreconditionFailed", "ConditionalRequestConflict"})


class S3Destination:
    """Objects in ``bucket`` at their key, metadata as S3 user metadata."""

    def __init__(self, client: "S3Client", bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def put(self, obj: RawResponseObject) -> None:
        """PutObject with ``If-None-Match: *``; a taken key raises ``ObjectExistsError``.

        A key taken by an earlier send of this same request is this write having succeeded.
        """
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
            if _written_by_an_earlier_send(error):
                logger.info("%s was already written by an earlier send of this request", obj.key)
                return
            if error.response.get("Error", {}).get("Code") in _KEY_TAKEN_CODES:
                raise ObjectExistsError(obj.key) from None
            raise


# WHY-NOT(_written_by_an_earlier_send): 409 is left out on purpose. It says the other write
# to the key is still in progress, so that write can still fail and leave no object; calling
# it written would drop a response that was already fetched.
def _written_by_an_earlier_send(error: ClientError) -> bool:
    """Whether a 412 on a conditional PutObject came from an earlier send of the same request.

    botocore resends a PutObject whose response never arrived. When S3 had completed the
    first send, the resend's ``If-None-Match: *`` meets that object and gets 412; the object
    is then this write's own. ``RetryAttempts`` counts every resend, also one after an error
    response that wrote nothing, so any 412 after a resend is read as the write's own. A 412
    on the first send is another writer's object.
    """
    return (
        error.response.get("Error", {}).get("Code") == "PreconditionFailed"
        and error.response.get("ResponseMetadata", {}).get("RetryAttempts", 0) > 0
    )
