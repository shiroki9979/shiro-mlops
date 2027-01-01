"""The single entry that sends the on-prem host's success signals (ADR-0021 §2.9)."""

import logging
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from shiro_mlops.core import success_signals
from shiro_mlops.core.config import Settings
from shiro_mlops.core.success_signals import SuccessSignal, cloudwatch_client, send_success_signal
from tests.success_signal_fakes import replace_cloudwatch

KEY = {"DATA_AWS_ACCESS_KEY_ID": "AKIADATALAYER", "DATA_AWS_SECRET_ACCESS_KEY": "data-secret"}
ENDPOINT = "https://monitoring.ap-northeast-1.amazonaws.com"


def _settings(**changes: Any) -> Settings:
    return Settings(_env_file=None, **{"SUCCESS_SIGNALS_ENABLED": True, **KEY, **changes})


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [item.getMessage() for item in caplog.records if item.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("signal", "metric"),
    [
        (SuccessSignal.RAW_IMPORT, "ImportSucceeded"),
        (SuccessSignal.BACKUP, "BackupSucceeded"),
    ],
)
def test_a_signal_is_one_data_point_of_its_own_metric_without_dimensions(
    signal: SuccessSignal,
    metric: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cloudwatch = replace_cloudwatch(monkeypatch)

    send_success_signal(_settings(), signal)

    assert cloudwatch.requests == [
        {"Namespace": "ShiroMlops/OnPrem", "MetricData": [{"MetricName": metric, "Value": 1.0}]}
    ]
    assert _warnings(caplog) == []


def test_with_the_switch_off_nothing_is_built_sent_or_warned(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Off is the default, and a stack without a key must not hear about it."""
    cloudwatch = replace_cloudwatch(monkeypatch)

    for signal in SuccessSignal:
        send_success_signal(Settings(_env_file=None), signal)

    assert (cloudwatch.clients_built, cloudwatch.requests) == (0, [])
    assert caplog.records == []


@pytest.mark.parametrize(
    ("error", "named"),
    [
        (EndpointConnectionError(endpoint_url=ENDPOINT), "EndpointConnectionError"),
        (ConnectTimeoutError(endpoint_url=ENDPOINT), "ConnectTimeoutError"),
        (ReadTimeoutError(endpoint_url=ENDPOINT), "ReadTimeoutError"),
        (
            ClientError(
                {
                    "Error": {
                        "Code": "AccessDenied",
                        "Message": "User: arn:aws:iam::111122223333:user/x is not authorized",
                    }
                },
                "PutMetricData",
            ),
            "AccessDenied",
        ),
    ],
    ids=["unreachable", "connect timeout", "read timeout", "denied"],
)
def test_a_signal_that_cannot_be_sent_is_one_warning_without_account_details(
    error: Exception,
    named: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    replace_cloudwatch(monkeypatch, error)

    send_success_signal(_settings(), SuccessSignal.BACKUP)

    assert _warnings(caplog) == [f"BackupSucceeded was not sent to CloudWatch: {named}"]
    assert "data-secret" not in caplog.text and "AKIADATALAYER" not in caplog.text


@pytest.mark.parametrize("missing", list(KEY))
def test_a_missing_key_is_one_warning_naming_the_variable(
    missing: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mocker
) -> None:
    """The Forecast View's upload key sits in the same container, where boto3 would find it."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFORECASTVIEW")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "forecast-view-secret")
    create_client = mocker.patch("boto3.client")

    send_success_signal(_settings(**{missing: ""}), SuccessSignal.RAW_IMPORT)

    [warning] = _warnings(caplog)
    assert [name for name in KEY if name in warning] == [missing]
    assert "data-secret" not in caplog.text and "AKIADATALAYER" not in caplog.text
    create_client.assert_not_called()


def test_a_host_that_cannot_start_a_thread_still_gets_only_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The backup or import is already done, so its run must not fail here."""

    def no_thread_left(_: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    cloudwatch = replace_cloudwatch(monkeypatch)
    monkeypatch.setattr(threading.Thread, "start", no_thread_left)

    send_success_signal(_settings(), SuccessSignal.BACKUP)

    assert _warnings(caplog) == ["BackupSucceeded was not sent to CloudWatch: RuntimeError"]
    assert cloudwatch.requests == []


def _answering(client: Any, status: int) -> list[Any]:
    """Answer the client's requests without the network; returns the requests it would have sent."""
    sent: list[Any] = []

    def answer(request: Any, **_: Any) -> AWSResponse:
        sent.append(request)
        response = AWSResponse(request.url, status, {}, None)
        response._content = b""
        return response

    client.meta.events.register("before-send.cloudwatch.PutMetricData", answer)
    return sent


def test_the_request_is_signed_with_the_data_layer_key_in_the_configured_region(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFORECASTVIEW")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "forecast-view-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "forecast-view-token")
    configured = _settings(AWS_DEFAULT_REGION="us-west-2")
    client = cloudwatch_client(configured)
    sent = _answering(client, 200)
    monkeypatch.setattr(success_signals, "cloudwatch_client", lambda _: client)

    send_success_signal(configured, SuccessSignal.RAW_IMPORT)

    [request] = sent
    headers = {name: str(value) for name, value in request.headers.items()}
    assert urlsplit(request.url)[:2] == ("https", "monitoring.us-west-2.amazonaws.com")
    assert "Credential=AKIADATALAYER/" in str(headers)
    assert "AKIAFORECASTVIEW" not in str(headers) and "forecast-view-token" not in str(headers)
    assert _warnings(caplog) == []


def test_a_failing_service_is_asked_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A retry could wait for as long as the server asks and would use up the time limit."""
    client = cloudwatch_client(_settings())
    sent = _answering(client, 503)
    monkeypatch.setattr(success_signals, "cloudwatch_client", lambda _: client)

    send_success_signal(_settings(), SuccessSignal.RAW_IMPORT)

    assert len(sent) == 1
    assert len(_warnings(caplog)) == 1


def test_the_clients_own_timeouts_add_up_to_less_than_the_time_limit() -> None:
    """One address's connection and response; the limit itself covers the name and more addresses."""
    config = cloudwatch_client(_settings()).meta.config

    assert config.connect_timeout + config.read_timeout < success_signals.TIME_LIMIT_SECONDS == 10


class HangingCloudWatch:
    """Answers only once released, as when a name cannot be resolved."""

    def __init__(self) -> None:
        self.released = threading.Event()

    def put_metric_data(self, **_: Any) -> None:
        self.released.wait()


@pytest.fixture
def hanging(monkeypatch: pytest.MonkeyPatch) -> Any:
    cloudwatch = HangingCloudWatch()
    monkeypatch.setattr(success_signals, "cloudwatch_client", lambda _: cloudwatch)
    yield cloudwatch
    cloudwatch.released.set()


def test_a_call_that_hangs_is_left_behind_at_the_time_limit(
    hanging: HangingCloudWatch, caplog: pytest.LogCaptureFixture
) -> None:
    send_success_signal(_settings(), SuccessSignal.RAW_IMPORT, time_limit_seconds=0.01)

    assert not hanging.released.is_set()
    assert _warnings(caplog) == ["ImportSucceeded was not sent to CloudWatch within 0.01 seconds"]


def test_the_wait_for_a_signal_is_ten_seconds_at_most(
    hanging: HangingCloudWatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited: list[float | None] = []
    join: Callable[..., None] = threading.Thread.join

    def join_at_once(thread: threading.Thread, timeout: float | None = None) -> None:
        if thread.name == "send-ImportSucceeded":
            waited.append(timeout)
            timeout = 0
        join(thread, timeout)

    monkeypatch.setattr(threading.Thread, "join", join_at_once)

    send_success_signal(_settings(), SuccessSignal.RAW_IMPORT)

    assert waited == [10.0]
