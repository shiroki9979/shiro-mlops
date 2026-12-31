"""The release PR's `terraform-plan` job plans all three Terraform layers.

The bootstrap and data layers are applied only by a person, so their plan must hold no change;
the main configuration keeps its safety rule (docs/reference/terraform-state-and-deployment.md).
Every layer is planned even when an earlier one fails, so reviewers see all three summaries.
"""

import shlex
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PLAN_SCRIPT = "scripts/plan_terraform.sh"


def _plan_steps() -> list[dict]:
    job = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]["terraform-plan"]
    return [step for step in job["steps"] if PLAN_SCRIPT in step.get("run", "")]


def _layer_and_rule(step: dict) -> tuple[str, bool]:
    args = shlex.split(step["run"])
    return args[args.index("--layer") + 1], "--no-changes" in args


def test_the_job_plans_each_layer_once_and_only_the_main_configuration_may_change() -> None:
    assert [_layer_and_rule(step) for step in _plan_steps()] == [
        ("bootstrap", True),
        ("main", False),
        ("data", True),
    ]


def test_every_layer_is_planned_with_the_plan_role_without_the_state_lock() -> None:
    for step in _plan_steps():
        args = shlex.split(step["run"])

        assert "--lock=false" in args
        assert args[args.index("--summary") + 1] == "$GITHUB_STEP_SUMMARY"
        assert args[-1] == "bucket=$TF_STATE_BUCKET"
        assert "--out" not in args


def test_a_failing_layer_does_not_skip_the_others() -> None:
    """A step runs after an earlier failure only when its `if` overrides the success() default."""
    for step in _plan_steps():
        condition = step["if"]

        assert "!cancelled()" in condition
        assert "steps.terraform.outcome == 'success'" in condition


def test_only_the_main_configuration_receives_the_budget_alert_email() -> None:
    for step in _plan_steps():
        layer, _ = _layer_and_rule(step)
        secrets = {name for name in step.get("env", {}) if name.startswith("TF_VAR_")}

        assert secrets == ({"TF_VAR_budget_alert_email"} if layer == "main" else set())
