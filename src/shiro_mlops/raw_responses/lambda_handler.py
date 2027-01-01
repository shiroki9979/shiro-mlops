"""The Lambda entry point: one scheduled event fetches one source into the raw-response bucket.

The event is ``{"source": "<source id>"}``. The bucket, the SSM parameter holding the CWA key
and the code version come from the environment; the key itself is read and decrypted at run
time, and only for CWA sources. A run that saves a well-formed response reports it to CloudWatch
(``metrics``), whose alarms notify when a source stays silent too long. A cold start logs the runtime's boto3 and botocore versions: the
zip carries no SDK, and the conditional writes need botocore 1.35 or later.
"""

import logging
import os
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

import boto3
import botocore

from shiro_mlops.raw_responses.fetch import FetchRuntime, fetch_source, utc_now
from shiro_mlops.raw_responses.http import Transport, UrllibTransport
from shiro_mlops.raw_responses.metrics import (
    PutMetricDataClient,
    cloudwatch_client,
    report_success,
)
from shiro_mlops.raw_responses.objects import Origin, Provenance
from shiro_mlops.raw_responses.s3 import S3Destination
from shiro_mlops.raw_responses.sources import Source, load_sources

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

# SYNC(infra/terraform/data/fetch.tf): the Lambda's handler path, these environment variable names
# and the schedules' event field; tests/unit/test_terraform_data_layer.py checks they agree.
BUCKET_ENV = "RAW_RESPONSES_BUCKET"
CWA_API_KEY_PARAMETER_ENV = "CWA_API_KEY_PARAMETER"
CODE_VERSION_ENV = "CODE_VERSION"
EVENT_SOURCE_FIELD = "source"
_REQUIRED_ENV = (BUCKET_ENV, CWA_API_KEY_PARAMETER_ENV, CODE_VERSION_ENV)
_PACKAGE_LOGGER = "shiro_mlops.raw_responses"

logging.getLogger(_PACKAGE_LOGGER).setLevel(logging.INFO)
logging.getLogger(__name__).info("boto3 %s, botocore %s", boto3.__version__, botocore.__version__)


class ConfigurationError(ValueError):
    """The run's environment or event is incomplete; the message names what is missing."""


class GetParameterClient(Protocol):
    """The part of a boto3 SSM client the handler calls."""

    def get_parameter(
        self,
        *,
        Name: str,  # noqa: N803 - boto3's keyword, matched by the real client
        WithDecryption: bool,  # noqa: N803 - boto3's keyword, matched by the real client
    ) -> Mapping[str, Any]:
        """SSM GetParameter; the response's ``Parameter.Value`` holds the decrypted value."""
        ...


def handler(event: Any, context: Any) -> dict[str, Any]:
    """AWS Lambda entry point."""
    return run(
        event,
        os.environ,
        s3_client=boto3.client("s3"),
        ssm_client=boto3.client("ssm"),
        metric_client=cloudwatch_client(),
        transport=UrllibTransport(),
    )


def run(
    event: Any,
    environ: Mapping[str, str],
    *,
    s3_client: "S3Client",
    ssm_client: GetParameterClient,
    metric_client: PutMetricDataClient,
    transport: Transport,
    clock: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Validate the configuration, then fetch the event's source into the bucket and report it."""
    missing = [name for name in _REQUIRED_ENV if not environ.get(name)]
    if missing:
        raise ConfigurationError(f"missing environment variables: {', '.join(missing)}")
    code_version = environ[CODE_VERSION_ENV]
    if not (code_version.isascii() and code_version.isprintable()):
        raise ConfigurationError(f"{CODE_VERSION_ENV} must be printable ASCII")
    source = _event_source(event)
    api_key = (
        _cwa_api_key(ssm_client, environ[CWA_API_KEY_PARAMETER_ENV])
        if source.requires_cwa_api_key
        else None
    )
    result = fetch_source(
        source,
        destination=S3Destination(s3_client, environ[BUCKET_ENV]),
        provenance=Provenance(Origin.CLOUD_FETCH, code_version),
        runtime=FetchRuntime(transport, clock, sleep),
        api_key=api_key,
    )
    report_success(metric_client, result.source, result.fetched_at)
    return {"source": result.source, "keys": list(result.keys)}


def _event_source(event: Any) -> Source:
    sources = load_sources()
    source_id = event.get(EVENT_SOURCE_FIELD) if isinstance(event, dict) else None
    if not isinstance(source_id, str) or source_id not in sources:
        raise ConfigurationError(
            f"the event's '{EVENT_SOURCE_FIELD}' must be one of: {', '.join(sorted(sources))}"
        )
    return sources[source_id]


def _cwa_api_key(ssm_client: GetParameterClient, parameter: str) -> str:
    value = ssm_client.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]["Value"]
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"SSM parameter {parameter} holds no CWA API key")
    return value
