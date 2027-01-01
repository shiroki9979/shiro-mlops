"""What the Terraform data layer (infra/terraform/data) may contain, and what it shares with Python:
what it hands the fetcher and the Discord forwarder, and the metrics its alarms watch.

A Terraform test cannot list a configuration's resources, read lifecycle settings or import
Python, so these read the blocks from the layer's .tf files; infra/terraform/data/tests/ asserts
the resources' attributes.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

import pytest

from shiro_mlops.backup import DAILY_PREFIX, FILES_PREFIX, MONTHLY_PREFIX
from shiro_mlops.core import success_signals
from shiro_mlops.core.success_signals import SuccessSignal
from shiro_mlops.discord import lambda_handler as notify_handler
from shiro_mlops.discord import webhook
from shiro_mlops.discord.alarm_message import discord_text
from shiro_mlops.pipelines.smoke_check import BACKUP_MAX_AGE
from shiro_mlops.raw_responses import lambda_handler, metrics
from shiro_mlops.raw_responses.sources import NOTIFY_STEP_MINUTES
from tests.discord_alarm_fixtures import ACCOUNT_ID, alarm_message

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_LAYER = REPO_ROOT / "infra" / "terraform" / "data"
MAIN_BRANCH_URL = "https://github.com/shiroki9979/shiro-mlops/blob/main/"
BLOCK = re.compile(
    r'^(?P<kind>resource|data|ephemeral)\s+"(?P<type>[^"]+)"\s+"(?P<name>[^"]+)"', re.MULTILINE
)


def _blocks(kind: str) -> list[tuple[str, str]]:
    return [
        (match["type"], match["name"])
        for path in sorted(DATA_LAYER.glob("*.tf"))
        for match in BLOCK.finditer(path.read_text(encoding="utf-8"))
        if match["kind"] == kind
    ]


def _resources() -> list[tuple[str, str]]:
    return _blocks("resource")


def _layer_source() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(DATA_LAYER.glob("*.tf")))


def _local(name: str) -> str:
    """The literal value of one local, without the quotes of a string."""
    match = re.search(rf'^  {name}\s*=\s*"?(?P<value>[^"\n]+)"?$', _layer_source(), re.MULTILINE)
    assert match, f"no literal local.{name} in the data layer"
    return match["value"]


def _resource_body(resource_type: str, name: str) -> str:
    """The text of one resource block, up to the closing brace at the start of a line."""
    source = _layer_source()
    match = re.search(
        rf'^resource\s+"{resource_type}"\s+"{name}"\s*\{{\n(?P<body>.*?)^\}}',
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"no resource {resource_type}.{name} in the data layer"
    return match["body"]


def test_the_data_layer_holds_the_user_the_cloud_fetch_backup_and_notification_resources() -> None:
    """Only the backup bucket has lifecycle rules; no managed policy, DLQ or secret parameter.

    The one subscription is the forwarding Lambda's: people subscribe their email by command.
    """
    assert sorted(_resources()) == sorted(
        [
            ("aws_iam_user", "onprem"),
            ("aws_iam_user_policy", "onprem_read_raw_responses"),
            ("aws_iam_user_policy", "onprem_write_backups"),
            ("aws_iam_user_policy", "onprem_send_success_signals"),
            ("aws_s3_bucket", "backups"),
            ("aws_s3_bucket_public_access_block", "backups"),
            ("aws_s3_bucket_versioning", "backups"),
            ("aws_s3_bucket_server_side_encryption_configuration", "backups"),
            ("aws_s3_bucket_lifecycle_configuration", "backups"),
            ("aws_s3_bucket_policy", "backups"),
            ("aws_s3_bucket", "raw_responses"),
            ("aws_s3_bucket_public_access_block", "raw_responses"),
            ("aws_s3_bucket_versioning", "raw_responses"),
            ("aws_s3_bucket_server_side_encryption_configuration", "raw_responses"),
            ("aws_s3_bucket_policy", "raw_responses"),
            ("aws_iam_role", "fetch"),
            ("aws_iam_role_policy", "fetch"),
            ("aws_lambda_function", "fetch"),
            ("aws_lambda_function_event_invoke_config", "fetch"),
            ("aws_cloudwatch_log_group", "fetch"),
            ("aws_iam_role", "fetch_scheduler"),
            ("aws_iam_role_policy", "fetch_scheduler"),
            ("aws_scheduler_schedule", "fetch"),
            ("aws_sns_topic", "notifications"),
            ("aws_sns_topic_policy", "notifications"),
            ("aws_sns_topic_subscription", "notify_discord"),
            ("aws_cloudwatch_metric_alarm", "fetch"),
            ("aws_cloudwatch_metric_alarm", "onprem"),
            ("aws_iam_role", "notify_discord"),
            ("aws_iam_role_policy", "notify_discord"),
            ("aws_lambda_function", "notify_discord"),
            ("aws_lambda_function_event_invoke_config", "notify_discord"),
            ("aws_lambda_permission", "notify_discord"),
            ("aws_cloudwatch_log_group", "notify_discord"),
        ]
    )


def test_terraform_never_creates_an_access_key_in_the_data_layer() -> None:
    """A person creates the data-layer user's key, so the secret never enters the state."""
    assert [name for kind, name in _resources() if kind == "aws_iam_access_key"] == []


@pytest.mark.parametrize("bucket", ["raw_responses", "backups"])
def test_a_data_bucket_cannot_be_destroyed_by_a_plan(bucket: str) -> None:
    body = _resource_body("aws_s3_bucket", bucket)

    assert re.search(r"lifecycle\s*\{[^}]*prevent_destroy\s*=\s*true", body)
    assert "force_destroy" not in body


def test_no_block_reads_or_creates_a_secret_parameter() -> None:
    """Terraform only names the CWA key's and the webhook URL's parameters: their values must
    never enter the plan or the state.
    """
    parameter_blocks = [
        (kind, block_type)
        for kind in ("resource", "data", "ephemeral")
        for block_type, _ in _blocks(kind)
        if block_type.startswith("aws_ssm_")
    ]

    assert parameter_blocks == []


def test_no_variable_of_the_layer_is_a_secret() -> None:
    """The release PR's plan passes no values, and a secret variable would enter the state."""
    assert not re.search(r"^\s*(sensitive|ephemeral)\s*=\s*true", _layer_source(), re.MULTILINE)


@pytest.mark.parametrize(
    ("function", "module"), [("fetch", lambda_handler), ("notify_discord", notify_handler)]
)
def test_each_lambda_runs_the_handler_its_package_defines(
    function: str, module: ModuleType
) -> None:
    body = _resource_body("aws_lambda_function", function)
    handler = re.search(r'^\s*handler\s*=\s*"(?P<path>[^"]+)"', body, re.MULTILINE)

    assert handler, f"aws_lambda_function.{function} sets no handler"
    assert handler["path"] == f"{module.__name__}.{module.handler.__name__}"


@pytest.mark.parametrize(
    ("function", "names"),
    [
        (
            "fetch",
            {
                lambda_handler.BUCKET_ENV,
                lambda_handler.CWA_API_KEY_PARAMETER_ENV,
                lambda_handler.CODE_VERSION_ENV,
            },
        ),
        ("notify_discord", {notify_handler.WEBHOOK_PARAMETER_ENV}),
    ],
)
def test_each_lambda_sets_exactly_the_environment_variables_its_handler_reads(
    function: str, names: set[str]
) -> None:
    body = _resource_body("aws_lambda_function", function)
    variables = re.search(r"variables\s*=\s*\{(?P<block>[^}]*)\}", body)

    assert variables, f"aws_lambda_function.{function} sets no environment variables"
    assert set(re.findall(r"^\s*(\w+)\s*=", variables["block"], re.MULTILINE)) == names


def test_the_alarms_watch_the_metric_a_successful_fetch_sends() -> None:
    """A name that drifts would leave every source in ALARM for good."""
    assert _local("fetch_metric_namespace") == metrics.NAMESPACE
    assert _local("fetch_metric_name") == metrics.METRIC_NAME
    assert _local("fetch_metric_dimension") == metrics.SOURCE_DIMENSION


def test_the_on_prem_alarms_watch_the_metrics_the_host_sends() -> None:
    """A name that drifts would leave them in ALARM for good, or keep the recovery from arriving."""
    assert _local("onprem_metric_namespace") == success_signals.NAMESPACE
    assert _local("onprem_import_metric_name") == SuccessSignal.RAW_IMPORT.value
    assert _local("onprem_backup_metric_name") == SuccessSignal.BACKUP.value


def test_the_backup_alarm_waits_as_long_as_the_smoke_check() -> None:
    """Else the notification could lead to a smoke check that still passes."""
    backup = re.search(
        r"^    backup = \{\n(?P<body>.*?)^    \}", _layer_source(), re.MULTILINE | re.DOTALL
    )
    assert backup
    silent_hours = re.search(r"^\s*silent_hours\s*=\s*(\d+)$", backup["body"], re.MULTILINE)

    assert silent_hours
    assert timedelta(hours=int(silent_hours[1])) == BACKUP_MAX_AGE


def test_the_host_and_the_cloud_fetch_send_to_different_namespaces() -> None:
    """Each key may write its own namespace only, so neither can fake the other's signals."""
    assert _local("onprem_metric_namespace") != _local("fetch_metric_namespace")


def _rendered_descriptions() -> dict[str, str]:
    """Each literal alarm description as Terraform renders it, by its item's name."""
    descriptions = [
        re.sub(r'\$\{urlencode\("([^"]+)"\)\}', lambda match: quote(match[1]), text)
        .replace("${local.notifications_guide_url}", _local("notifications_guide_url"))
        .replace("\\n", "\n")
        for text in re.findall(
            r'^\s*alarm_description\s*=\s*"(.+)"$', _layer_source(), re.MULTILINE
        )
    ]
    return {text.splitlines()[0]: text for text in descriptions}


@pytest.mark.parametrize(
    ("item", "section"), [("地端匯入", "地端匯入停擺"), ("地端備份", "地端備份停擺")]
)
@pytest.mark.parametrize(("state", "shown"), [("ALARM", "異常"), ("OK", "恢復")])
def test_discord_names_the_stalled_item_and_links_to_its_section(
    item: str, section: str, state: str, shown: str
) -> None:
    message = alarm_message(
        AlarmDescription=_rendered_descriptions()[item],
        NewStateValue=state,
        StateChangeTime="2027-01-05T21:03:30.123+0000",
    )

    text = discord_text(json.dumps(message))

    assert text == (
        f"【{shown}】{item}\n"
        f"處理方式：{MAIN_BRANCH_URL}docs/how-to/handle-notifications.md#{quote(section)}\n"
        "狀態改變時刻：2027-01-06 05:03:30（台灣時間，UTC+08:00）"
    )
    assert ACCOUNT_ID not in text and "arn:" not in text


def test_every_threshold_the_source_list_accepts_is_a_whole_number_of_alarm_periods() -> None:
    assert int(_local("fetch_alarm_period_seconds")) == NOTIFY_STEP_MINUTES * 60


def test_the_forwarder_has_time_for_every_retry_and_reading_the_parameter() -> None:
    """A run cut off by the timeout would log no reason.

    urllib waits for each of Discord's addresses in turn, so a request can take its time limit
    once per address. 30 seconds are for the cold start and what no time limit bounds.
    """
    addresses = 7
    body = _resource_body("aws_lambda_function", "notify_discord")
    timeout = re.search(r"^\s*timeout\s*=\s*(\d+)$", body, re.MULTILINE)
    worst_case = (
        notify_handler.SSM_CONNECT_TIMEOUT_SECONDS
        + notify_handler.SSM_READ_TIMEOUT_SECONDS
        + webhook.MAX_ATTEMPTS * addresses * webhook.REQUEST_TIMEOUT_SECONDS
        + webhook.MAX_TOTAL_WAIT_SECONDS
    )

    assert timeout
    assert int(timeout[1]) >= worst_case + 30


def test_the_alarms_link_to_a_section_of_the_guide_that_exists() -> None:
    guide = _local("notifications_guide_url")
    sections = re.findall(
        r'alarm_description\s*=.*\$\{local\.notifications_guide_url\}#\$\{urlencode\("([^"]+)"\)\}',
        _layer_source(),
    )

    assert guide.startswith(MAIN_BRANCH_URL)
    text = (REPO_ROOT / guide.removeprefix(MAIN_BRANCH_URL)).read_text(encoding="utf-8")
    headings = re.findall(r"^#{2,} (.+)$", text, re.MULTILINE)
    assert sections, "no alarm description links to a section of the guide"
    assert [section for section in sections if section not in headings] == []


def test_each_schedule_sends_the_source_in_the_field_the_handler_reads() -> None:
    body = _resource_body("aws_scheduler_schedule", "fetch")
    event = re.search(r"input\s*=\s*jsonencode\(\{\s*(?P<field>\w+)\s*=\s*each\.key\s*\}\)", body)

    assert event, "aws_scheduler_schedule.fetch sends no {<field> = each.key} input"
    assert event["field"] == lambda_handler.EVENT_SOURCE_FIELD


def test_the_lifecycle_expires_exactly_the_prefixes_the_backup_writes_dumps_to() -> None:
    """A prefix that drifts would keep dumps for ever, or expire the model files."""
    body = _resource_body("aws_s3_bucket_lifecycle_configuration", "backups")
    prefixes = re.findall(r'prefix\s*=\s*"([^"]*)"', body)

    assert set(prefixes) == {DAILY_PREFIX, MONTHLY_PREFIX, "dumps/"}
    assert not FILES_PREFIX.startswith(tuple(prefixes))
