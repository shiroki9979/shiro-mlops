"""The on-prem host's success signals: one CloudWatch data point per successful import or backup.

An alarm in infra/terraform/data/onprem_notifications.tf notifies when one of them has not
arrived for too long, which also covers a host that is down (ADR-0021 §2.9). Only the host turns
the switch on; another stack's signals would hide that the host has stopped.
"""

import logging
from enum import StrEnum
from threading import Thread
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from shiro_mlops.core.config import Settings

# SYNC(infra/terraform/data/onprem_notifications.tf): the alarms watch this namespace and the
# metrics below, and the host's key may write only this namespace;
# tests/unit/test_terraform_data_layer.py checks they agree.
NAMESPACE = "ShiroMlops/OnPrem"


class SuccessSignal(StrEnum):
    """What succeeded; the value is its metric's name."""

    RAW_IMPORT = "ImportSucceeded"
    BACKUP = "BackupSucceeded"


TIME_LIMIT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 3
READ_TIMEOUT_SECONDS = 5
logger = logging.getLogger(__name__)


def send_success_signal(
    settings: "Settings", signal: SuccessSignal, *, time_limit_seconds: float = TIME_LIMIT_SECONDS
) -> None:
    """Send one data point, dated by CloudWatch on receipt; do nothing where the switch is off.

    Never raises: what succeeded stays a success, so a signal that cannot be sent is one warning,
    even on a host that cannot start another thread.
    It returns within ``time_limit_seconds``; a call still running then is left behind and may
    yet arrive.
    """
    if not settings.SUCCESS_SIGNALS_ENABLED:
        return
    failures: list[Exception] = []

    def send() -> None:
        try:
            cloudwatch_client(settings).put_metric_data(
                Namespace=NAMESPACE, MetricData=[{"MetricName": signal.value, "Value": 1.0}]
            )
        except Exception as error:
            failures.append(error)

    # SYNC(src/shiro_mlops/raw_responses/metrics.py): the same bounded call for the cloud fetch, whose
    # zip holds only its own package, so it cannot be shared.
    # WHY-NOT(Thread): the client's timeouts alone do not bound the call. They cover neither
    # resolving the name nor more than one address, each of which may wait again.
    sending = Thread(target=send, name=f"send-{signal.value}", daemon=True)
    try:
        sending.start()
        sending.join(time_limit_seconds)
    except Exception as error:
        failures.append(error)
    if sending.is_alive():
        logger.warning(
            "%s was not sent to CloudWatch within %g seconds", signal.value, time_limit_seconds
        )
    elif failures:
        logger.warning("%s was not sent to CloudWatch: %s", signal.value, _described(failures[0]))


def cloudwatch_client(settings: "Settings") -> Any:
    """A client that signs with the data layer user's key and makes one attempt per call.

    A retry's backoff can follow a server-sent wait of several seconds, and the next import or
    backup sends a signal of its own.
    """
    # WHY-NOT(boto3): imported here, not at the top, as is data_layer_s3, which loads it. The
    # importer loads this module and must itself load without the AWS SDK
    # (tests/unit/test_raw_import_boundary.py).
    import boto3
    from botocore.config import Config

    from shiro_mlops.core.data_layer_s3 import data_layer_credentials

    access_key_id, secret_access_key = data_layer_credentials(settings)
    return boto3.client(
        "cloudwatch",
        region_name=settings.AWS_DEFAULT_REGION,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        config=Config(
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            read_timeout=READ_TIMEOUT_SECONDS,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def _described(error: Exception) -> str:
    """The missing variables, the AWS error code or the exception type.

    Other messages can hold the account, the user or parts of the request.
    """
    from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError

    if isinstance(error, MissingDataLayerKeyError):
        return str(error)
    response = getattr(error, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    return str(code or type(error).__name__)
