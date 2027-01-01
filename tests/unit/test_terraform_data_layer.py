"""What the Terraform data layer (infra/terraform/data) may contain, and what it hands the fetcher.

A Terraform test cannot list a configuration's resources, read lifecycle settings or import
Python, so these read the blocks from the layer's .tf files; infra/terraform/data/tests/ asserts
the resources' attributes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from shiro_mlops.backup import DAILY_PREFIX, FILES_PREFIX, MONTHLY_PREFIX
from shiro_mlops.raw_responses import lambda_handler

DATA_LAYER = Path(__file__).resolve().parents[2] / "infra" / "terraform" / "data"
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


def _resource_body(resource_type: str, name: str) -> str:
    """The text of one resource block, up to the closing brace at the start of a line."""
    source = "\n".join(path.read_text(encoding="utf-8") for path in sorted(DATA_LAYER.glob("*.tf")))
    match = re.search(
        rf'^resource\s+"{resource_type}"\s+"{name}"\s*\{{\n(?P<body>.*?)^\}}',
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"no resource {resource_type}.{name} in the data layer"
    return match["body"]


def test_the_data_layer_holds_the_user_the_cloud_fetch_and_the_backup_resources() -> None:
    """Only the backup bucket has lifecycle rules; no managed policy, DLQ or key parameter."""
    assert sorted(_resources()) == sorted(
        [
            ("aws_iam_user", "onprem"),
            ("aws_iam_user_policy", "onprem_read_raw_responses"),
            ("aws_iam_user_policy", "onprem_write_backups"),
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


def test_no_block_reads_or_creates_the_cwa_key_parameter() -> None:
    """Terraform only names the parameter: its value must never enter the plan or the state."""
    parameter_blocks = [
        (kind, block_type)
        for kind in ("resource", "data", "ephemeral")
        for block_type, _ in _blocks(kind)
        if block_type.startswith("aws_ssm_")
    ]

    assert parameter_blocks == []


def test_the_lambda_runs_the_handler_the_package_defines() -> None:
    body = _resource_body("aws_lambda_function", "fetch")
    handler = re.search(r'^\s*handler\s*=\s*"(?P<path>[^"]+)"', body, re.MULTILINE)

    assert handler, "aws_lambda_function.fetch sets no handler"
    assert handler["path"] == f"{lambda_handler.__name__}.{lambda_handler.handler.__name__}"


def test_the_lambda_sets_exactly_the_environment_variables_the_handler_reads() -> None:
    body = _resource_body("aws_lambda_function", "fetch")
    variables = re.search(r"variables\s*=\s*\{(?P<block>[^}]*)\}", body)

    assert variables, "aws_lambda_function.fetch sets no environment variables"
    assert set(re.findall(r"^\s*(\w+)\s*=", variables["block"], re.MULTILINE)) == {
        lambda_handler.BUCKET_ENV,
        lambda_handler.CWA_API_KEY_PARAMETER_ENV,
        lambda_handler.CODE_VERSION_ENV,
    }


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
