"""The forwarding Lambda: configuration, the webhook read at run time, and what fails."""

import json
import logging
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from shiro_mlops.discord.lambda_handler import (
    WEBHOOK_PARAMETER_ENV,
    ConfigurationError,
    run,
    ssm_client,
)
from shiro_mlops.discord.webhook import MAX_ATTEMPTS, DiscordSendError, Reply
from tests.discord_alarm_fixtures import ACCOUNT_ID, alarm_message, sns_event
from tests.discord_fakes import SECRET_PARTS, WEBHOOK_URL, FakeTransport, Sleeps, reply

PARAMETER = "/shiro-mlops/data/discord-webhook-url"
ENVIRON = {WEBHOOK_PARAMETER_ENV: PARAMETER}


def _run(event: Any, replies: list[Reply | Exception], *, value: str = WEBHOOK_URL) -> list[str]:
    """Run once against a stubbed SSM; the texts posted to Discord."""
    ssm = boto3.client(
        "ssm",
        region_name="ap-northeast-1",
        aws_access_key_id="AKIAEXAMPLEONLY",
        aws_secret_access_key="offline-test-secret",
    )
    transport = FakeTransport(replies)
    with Stubber(ssm) as stub:
        stub.add_response(
            "get_parameter",
            {"Parameter": {"Name": PARAMETER, "Type": "SecureString", "Value": value}},
            {"Name": PARAMETER, "WithDecryption": True},
        )
        run(event, ENVIRON, ssm=ssm, transport=transport, sleep=Sleeps())
        stub.assert_no_pending_responses()
    assert all(post.url.startswith(WEBHOOK_URL) for post in transport.posts)
    return [json.loads(post.body)["content"] for post in transport.posts]


def test_an_alarm_notification_is_posted_to_the_webhook_in_the_parameter() -> None:
    (text,) = _run(sns_event(alarm_message()), [reply(200)])

    assert text.startswith("【異常】外部資料的雲端抓取：cwa_observation")


@pytest.mark.parametrize(
    "event",
    [
        sns_event("Budget exceeded for account 111122223333"),
        sns_event(alarm_message(NewStateValue="INSUFFICIENT_DATA")),
        {"Records": []},
        {"Records": [{"Sns": {}}]},
        {"source": "taipower_supply_demand", "account": ACCOUNT_ID},
        None,
    ],
    ids=["other-message", "other-state", "no-records", "no-message", "other-event", "nothing"],
)
def test_an_unrecognised_event_posts_the_fixed_text_and_logs_one_bare_warning(
    event: Any, caplog: pytest.LogCaptureFixture
) -> None:
    assert _run(event, [reply(200)]) == ["收到無法辨識的通知，請查看 email。"]

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert ACCOUNT_ID not in caplog.text
    assert "Budget" not in caplog.text


def test_the_missing_environment_variable_is_named_before_anything_is_read() -> None:
    class NoCalls:
        def get_parameter(self, **request: Any) -> dict[str, Any]:
            raise AssertionError("nothing may be read")

    transport = FakeTransport([])

    with pytest.raises(ConfigurationError, match=WEBHOOK_PARAMETER_ENV):
        run(sns_event(alarm_message()), {}, ssm=NoCalls(), transport=transport)

    assert transport.posts == []


def test_an_empty_parameter_fails_naming_the_parameter() -> None:
    with pytest.raises(ConfigurationError, match=PARAMETER):
        _run(sns_event(alarm_message()), [], value="")


@pytest.mark.parametrize(
    "replies",
    [[reply(404)], [reply(500)] * MAX_ATTEMPTS, [TimeoutError()] * MAX_ATTEMPTS],
    ids=["404", "500", "timeout"],
)
def test_a_message_discord_did_not_take_ends_the_run_with_an_error(
    replies: list[Reply | Exception], caplog: pytest.LogCaptureFixture
) -> None:
    """Lambda resends the asynchronous invocation only when the run raises."""
    caplog.set_level(logging.DEBUG, logger="shiro_mlops")

    with pytest.raises(DiscordSendError) as caught:
        _run(sns_event(alarm_message()), replies)

    assert [part for part in SECRET_PARTS if part in f"{caught.value!r}{caplog.text}"] == []


def test_an_unreadable_parameter_ends_the_run_with_an_error() -> None:
    class Denied:
        def get_parameter(self, **request: Any) -> dict[str, Any]:
            raise ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")

    with pytest.raises(ClientError, match="ParameterNotFound"):
        run(sns_event(alarm_message()), ENVIRON, ssm=Denied(), transport=FakeTransport([]))


def test_the_parameter_is_read_once_with_timeouts_of_ten_seconds_at_most_in_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The function's timeout counts them once, for one address
    (tests/unit/test_terraform_data_layer.py)."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    config = ssm_client().meta.config

    assert config.retries["total_max_attempts"] == 1
    assert config.connect_timeout + config.read_timeout <= 10
