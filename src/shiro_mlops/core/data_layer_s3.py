"""The key and the S3 client of the on-prem host's data-layer identity (ADR-0021 §2.8).

Every client the platform opens on a data-layer bucket is built here (the cloud fetcher runs
under its own role), and the success signals' client (src/shiro_mlops/core/success_signals.py)
takes its key from here, so a missing key fails in one way:
naming the variable, instead of signing with whatever boto3 finds in the environment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3

if TYPE_CHECKING:
    from botocore.config import Config
    from mypy_boto3_s3 import S3Client

    from shiro_mlops.core.config import Settings


class MissingDataLayerKeyError(ValueError):
    """Something of the data layer is to be used, but its access key is not configured."""


def data_layer_credentials(settings: Settings) -> tuple[str, str]:
    """The access key ID and secret from ``DATA_AWS_*``, in that order.

    Raises ``MissingDataLayerKeyError`` when either is empty.
    """
    key = {
        "DATA_AWS_ACCESS_KEY_ID": settings.DATA_AWS_ACCESS_KEY_ID,
        "DATA_AWS_SECRET_ACCESS_KEY": settings.DATA_AWS_SECRET_ACCESS_KEY.get_secret_value(),
    }
    missing = [name for name, value in key.items() if not value]
    if missing:
        raise MissingDataLayerKeyError(
            f"{' and '.join(missing)} must be set to use the data layer; "
            "the Forecast View's upload key and boto3's default credentials are not used instead"
        )
    return key["DATA_AWS_ACCESS_KEY_ID"], key["DATA_AWS_SECRET_ACCESS_KEY"]


def data_layer_s3_client(settings: Settings, config: Config | None = None) -> S3Client:
    """Build the client from ``DATA_AWS_*``; raise ``MissingDataLayerKeyError`` when either is empty.

    ``config`` replaces botocore's defaults, such as its timeouts.
    """
    access_key_id, secret_access_key = data_layer_credentials(settings)
    return boto3.client(
        "s3",
        region_name=settings.AWS_DEFAULT_REGION,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        config=config,
    )
