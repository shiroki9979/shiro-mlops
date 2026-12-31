"""Offline tests for the no-changes rule of scripts/check_plan_safety.py.

The release PR plans the bootstrap and data layers with `--require-no-changes`: a person applies
those layers, so any resource or output change left in the plan fails the job
(docs/reference/terraform-state-and-deployment.md). Each test feeds `main()` a
`terraform show -json` plan from tests/fixtures/terraform_plan/.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from check_plan_safety import main

PLAN_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "terraform_plan"


def _check(fixture: str, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple[int, str]:
    exit_code = main(["--require-no-changes", *extra, str(PLAN_FIXTURES / fixture)])
    return exit_code, capsys.readouterr().out


def _change_lines(summary: str) -> list[str]:
    section = summary.split("### Changes", 1)[1]
    return [line for line in section.splitlines() if line.startswith("- ")]


def test_plan_without_resource_changes_has_no_changes(capsys) -> None:
    """Terraform leaves out resource_changes when the configuration has no resources."""
    exit_code, summary = _check("empty.json", capsys)

    assert exit_code == 0
    assert "**Result: no changes**" in summary
    assert "### Changes" not in summary


def test_plan_that_only_reads_and_keeps_resources_and_outputs_has_no_changes(capsys) -> None:
    exit_code, summary = _check("no_op_and_read.json", capsys)

    assert exit_code == 0
    assert "**Result: no changes**" in summary


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "create_only.json",
            [
                "- `aws_s3_bucket.forecast_view`: create",
                "- `aws_cloudfront_distribution.forecast_view`: create",
            ],
        ),
        ("update_in_place.json", ["- `aws_cloudfront_distribution.forecast_view`: update"]),
        ("delete.json", ["- `aws_budgets_budget.monthly`: delete"]),
        (
            "replace_delete_before_create.json",
            ["- `aws_cloudfront_distribution.forecast_view`: replace (delete, then create)"],
        ),
        (
            "replace_create_before_delete.json",
            ["- `aws_cloudfront_distribution.forecast_view`: replace (create, then delete)"],
        ),
        ("forget.json", ["- `aws_iam_user.publisher`: forget"]),
    ],
)
def test_any_resource_change_fails_and_is_listed(fixture, expected, capsys) -> None:
    exit_code, summary = _check(fixture, capsys)

    assert exit_code == 1
    assert "**Result: changes pending**" in summary
    assert _change_lines(summary) == expected


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("import_no_op.json", ["- `aws_iam_user.onprem`: import"]),
        ("move_no_op.json", ["- `aws_iam_user.host`: move from `aws_iam_user.old`"]),
        (
            "import_and_update.json",
            ["- `aws_iam_user.onprem`: update, import, move from `aws_iam_user.old`"],
        ),
    ],
)
def test_a_pending_import_or_move_fails_even_when_its_actions_are_no_op(
    fixture, expected, capsys
) -> None:
    """Applying such a plan still writes the state, so the layer is not yet applied."""
    exit_code, summary = _check(fixture, capsys)

    assert exit_code == 1
    assert "**Result: changes pending**: 1 resource change(s)" in summary
    assert _change_lines(summary) == expected


def test_the_summary_leaves_out_the_import_id(capsys) -> None:
    _, summary = _check("import_no_op.json", capsys)

    assert "shiro-mlops-data-onprem" not in summary


def test_an_output_change_alone_fails(capsys) -> None:
    exit_code, summary = _check("output_changes_only.json", capsys)

    assert exit_code == 1
    assert "**Result: changes pending**: 0 resource change(s) and 1 output change(s)" in summary
    assert _change_lines(summary) == ["- output `onprem_user_arn`: create"]


def test_summary_names_addresses_outputs_and_actions_but_no_values(capsys) -> None:
    _, summary = _check("output_changes_only.json", capsys)

    assert "arn:aws:iam::" not in summary
    assert "shiro-mlops-data-onprem" not in summary


def test_failing_summary_says_how_a_person_clears_it(capsys) -> None:
    _, summary = _check("create_only.json", capsys)

    assert "applied only by a person" in summary


def test_label_names_the_layer_in_the_heading(capsys) -> None:
    _, summary = _check("empty.json", capsys, "--label", "infra/terraform/data")

    assert summary.startswith("## Terraform plan no-changes check: infra/terraform/data\n")


def test_malformed_output_changes_exit_2(tmp_path, capsys) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text('{"output_changes": {"name": {"before": null}}}', encoding="utf-8")

    exit_code = main(["--require-no-changes", str(plan)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == ""
    assert "not a `terraform show -json` plan" in captured.err
