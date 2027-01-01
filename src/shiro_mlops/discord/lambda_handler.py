"""The Lambda entry point: one SNS notification becomes one Discord message.

The environment names the SSM parameter holding the webhook URL; the URL itself is read and
decrypted on every run, so replacing it needs no deployment. A run that could not deliver raises,
and Lambda resends the asynchronous invocation.
"""

import logging
import os
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import boto3
from botocore.config import Config

from shiro_mlops.discord.alarm_message import UNRECOGNISED_MESSAGE, discord_text
from shiro_mlops.discord.webhook import Transport, UrllibTransport, send_message

# SYNC(infra/terraform/data/notifications.tf): the Lambda's handler path, this environment variable
# name and a timeout that covers the time limits here and in webhook.py;
# tests/unit/test_terraform_data_layer.py checks they agree.
WEBHOOK_PARAMETER_ENV = "DISCORD_WEBHOOK_URL_PARAMETER"
SSM_CONNECT_TIMEOUT_SECONDS = 3
SSM_READ_TIMEOUT_SECONDS = 5
_PACKAGE_LOGGER = "shiro_mlops.discord"

logging.getLogger(_PACKAGE_LOGGER).setLevel(logging.INFO)
logger = logging.getLogger(__name__)


class ConfigurationError(ValueError):
    """The run's environment or parameter is incomplete; the message names what is missing."""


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


def handler(event: Any, context: Any) -> None:
    """AWS Lambda entry point."""
    run(event, os.environ, ssm=ssm_client(), transport=UrllibTransport())


def ssm_client(region_name: str | None = None) -> Any:
    """An SSM client that tries once within its time limit; Lambda's resend is the retry."""
    return boto3.client(
        "ssm",
        region_name=region_name,
        config=Config(
            connect_timeout=SSM_CONNECT_TIMEOUT_SECONDS,
            read_timeout=SSM_READ_TIMEOUT_SECONDS,
            retries={"total_max_attempts": 1, "mode": "standard"},
        ),
    )


def run(
    event: Any,
    environ: Mapping[str, str],
    *,
    ssm: GetParameterClient,
    transport: Transport,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Forward the event's notification to the webhook the environment's parameter holds."""
    parameter = environ.get(WEBHOOK_PARAMETER_ENV)
    if not parameter:
        raise ConfigurationError(f"missing environment variable: {WEBHOOK_PARAMETER_ENV}")
    text = discord_text(_sns_message(event))
    if text == UNRECOGNISED_MESSAGE:
        logger.warning("unrecognised notification; forwarding the fixed message")
    send_message(_webhook_url(ssm, parameter), text, transport=transport, sleep=sleep)
    logger.info("notification forwarded to Discord")


def _sns_message(event: Any) -> str:
    """The notification's message, or an empty one; SNS invokes with one record per message."""
    try:
        message = event["Records"][0]["Sns"]["Message"]
    except (KeyError, IndexError, TypeError):
        return ""
    return message if isinstance(message, str) else ""


def _webhook_url(ssm: GetParameterClient, parameter: str) -> str:
    value = ssm.get_parameter(Name=parameter, WithDecryption=True)["Parameter"]["Value"]
    if not isinstance(value, str) or not value:
        raise ConfigurationError(f"SSM parameter {parameter} holds no webhook URL")
    return value
