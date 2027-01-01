"""The checks that judge a PR's changed range run on PRs into `dev`, not on PRs into `main`.

A release PR's range holds every change since the last release, each already checked in its own
PR into `dev`, and comments older than the rule would fail there. The other PRs into `main`,
stop-loss PRs, only touch `serving/` and `tasks/` (docs/reference/github-rulesets.md §2.1).
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NOT_INTO_MAIN = "github.event_name == 'pull_request' && github.base_ref != 'main'"


@pytest.mark.parametrize("check", ["doc-dates", "comment-kinds"])
def test_range_checks_run_only_on_prs_that_do_not_target_main(check: str) -> None:
    steps = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]["docs"]["steps"]

    conditions = [step.get("if") for step in steps if f" {check} " in step.get("run", "")]

    assert conditions == [NOT_INTO_MAIN]
