"""The success signal of a cloud fetch: one CloudWatch data point per well-formed, saved response.

Each source's alarm in infra/terraform/data/notifications.tf notifies when no data point arrives
for the source's ``notify_after_minutes``. The namespace belongs to the cloud fetch alone, so a
leaked on-prem key, limited to another namespace, cannot fake these signals.
"""

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from threading import Thread
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# SYNC(infra/terraform/data/notifications.tf): the alarms watch this namespace, metric and
# dimension and the fetch role may write only this namespace;
# tests/unit/test_terraform_data_layer.py checks they agree.
NAMESPACE = "ShiroMlops/CloudFetch"
METRIC_NAME = "FetchSucceeded"
SOURCE_DIMENSION = "Source"

TIME_LIMIT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 3
READ_TIMEOUT_SECONDS = 5
logger = logging.getLogger(__name__)


class PutMetricDataClient(Protocol):
    """The part of a boto3 CloudWatch client that reporting a success calls."""

    def put_metric_data(
        self,
        *,
        Namespace: str,  # noqa: N803 - boto3's keyword, matched by the real client
        MetricData: Sequence[Mapping[str, Any]],  # noqa: N803 - boto3's keyword, matched by the real client
    ) -> Any:
        """CloudWatch PutMetricData."""
        ...


def cloudwatch_client() -> Any:
    """A CloudWatch client that makes one attempt per call.

    A retry's backoff can follow a server-sent wait of several seconds, and one lost data point
    matters little when an alarm needs every period of its window to be empty.
    """
    return boto3.client(
        "cloudwatch",
        config=Config(
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            read_timeout=READ_TIMEOUT_SECONDS,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def report_success(client: PutMetricDataClient, source_id: str, fetched_at: datetime) -> None:
    """Send one data point of 1 at ``fetched_at``; a failure is logged and never raised.

    It returns within ``TIME_LIMIT_SECONDS``, inside the margin of the Lambda's timeout
    (infra/terraform/data/fetch.tf). A call still running then is left behind; Lambda freezes it with
    the run, and it may yet arrive when the next one starts.
    """
    data_point = {
        "MetricName": METRIC_NAME,
        "Dimensions": [{"Name": SOURCE_DIMENSION, "Value": source_id}],
        "Timestamp": fetched_at,
        "Value": 1.0,
    }
    failures: list[Exception] = []

    def send() -> None:
        try:
            client.put_metric_data(Namespace=NAMESPACE, MetricData=[data_point])
        except Exception as error:
            failures.append(error)

    # SYNC(src/shiro_mlops/core/success_signals.py): the same bounded call; the zip holds only this
    # package, so it cannot be shared.
    # WHY-NOT(Thread): the client's timeouts alone do not bound the call. They do not cover resolving
    # the name, each of the endpoint's addresses waits again, and a slow response restarts the read.
    sending = Thread(target=send, name=f"report-{source_id}", daemon=True)
    try:
        sending.start()
        sending.join(TIME_LIMIT_SECONDS)
    # WHY-NOT(Exception): the response is already saved, so raising would only make Lambda fetch
    # the source again.
    except Exception as error:
        failures.append(error)
    if sending.is_alive():
        logger.warning(
            "%s saved, but its success metric was not sent within %g seconds",
            source_id,
            TIME_LIMIT_SECONDS,
        )
    elif failures:
        logger.warning(
            "%s saved, but its success metric was not sent: %s", source_id, _name(failures[0])
        )


def _name(error: Exception) -> str:
    """The AWS error code or the exception type; messages can hold ARNs and request details."""
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code", "ClientError"))
    return type(error).__name__
