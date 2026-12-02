"""Offline tests for the PR branch-flow guard in scripts/check_branch_flow.py.

Feature and fix PRs go to `dev`; `main` takes `dev` release PRs plus the stop-loss shortcut
(ADR-0020 §2.8): a PR whose changes all sit under `serving/`, or that only deletes task configs
together with their desired states.
Changes are given as `git diff --name-status -z --no-renames` output.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from check_branch_flow import branch_flow_problem, main


def name_status(*changes: tuple[str, str]) -> str:
    return "".join(f"{status}\0{path}\0" for status, path in changes)


def test_any_pr_into_dev_passes() -> None:
    changes = name_status(("M", "src/shiro_mlops/service/api.py"))

    assert branch_flow_problem("dev", "feat/x", changes) is None


def test_a_release_pr_from_dev_into_main_passes() -> None:
    changes = name_status(("M", "src/shiro_mlops/service/api.py"), ("A", "tasks/new_task.toml"))

    assert branch_flow_problem("main", "dev", changes) is None


@pytest.mark.parametrize("status", ["A", "M", "D"])
def test_a_pr_changing_only_desired_states_may_go_straight_into_main(status: str) -> None:
    changes = name_status((status, "serving/dynamic_horizon_forecast.toml"))

    assert branch_flow_problem("main", "unpin-forecast", changes) is None


def test_retiring_a_task_by_deleting_its_config_and_desired_state_may_go_into_main() -> None:
    changes = name_status(
        ("D", "tasks/load_pattern_anomaly.toml"), ("D", "serving/load_pattern_anomaly.toml")
    )

    assert branch_flow_problem("main", "retire-anomaly", changes) is None


@pytest.mark.parametrize("status", ["A", "M"])
def test_adding_or_changing_a_task_config_is_not_a_stop_loss(status: str) -> None:
    changes = name_status(
        (status, "tasks/high_load_alert.toml"), ("M", "serving/high_load_alert.toml")
    )

    problem = branch_flow_problem("main", "tweak-alert", changes)

    assert problem is not None
    assert "tasks/high_load_alert.toml" in problem


def test_deleting_a_task_config_without_its_desired_state_is_blocked() -> None:
    """Every deployed task has a desired state, so a retirement deletes both (#486)."""
    changes = name_status(("D", "tasks/load_pattern_anomaly.toml"))

    problem = branch_flow_problem("main", "retire-anomaly", changes)

    assert problem is not None
    assert "serving/load_pattern_anomaly.toml" in problem


def test_retiring_one_task_while_changing_another_tasks_desired_state_is_blocked() -> None:
    changes = name_status(
        ("D", "tasks/load_pattern_anomaly.toml"),
        ("D", "serving/load_pattern_anomaly.toml"),
        ("M", "serving/high_load_alert.toml"),
    )

    problem = branch_flow_problem("main", "retire-and-pin", changes)

    assert problem is not None
    assert "serving/high_load_alert.toml" in problem
    assert "tasks/load_pattern_anomaly.toml" not in problem


def test_deleting_a_file_nested_under_tasks_is_not_a_task_retirement() -> None:
    changes = name_status(("D", "tasks/archive/old.toml"))

    assert branch_flow_problem("main", "cleanup", changes) is not None


def test_a_stop_loss_pr_carrying_any_other_file_is_blocked() -> None:
    changes = name_status(
        ("M", "serving/dynamic_horizon_forecast.toml"), ("M", "src/shiro_mlops/service/api.py")
    )

    problem = branch_flow_problem("main", "unpin-forecast", changes)

    assert problem is not None
    assert "src/shiro_mlops/service/api.py" in problem
    assert "serving/dynamic_horizon_forecast.toml" not in problem


def test_a_pr_into_main_with_no_changes_is_blocked() -> None:
    assert branch_flow_problem("main", "empty", "") is not None


def test_main_reads_the_changes_file_and_exits_non_zero_on_a_blocked_pr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changes = tmp_path / "changes"
    changes.write_text(name_status(("M", "README.md")), encoding="utf-8")

    code = main(["--base-ref", "main", "--head-ref", "docs-fix", "--changes", str(changes)])

    assert code == 1
    assert "::error" in capsys.readouterr().out


def test_main_exits_zero_on_a_stop_loss_pr(tmp_path: Path) -> None:
    changes = tmp_path / "changes"
    changes.write_text(name_status(("M", "serving/high_load_alert.toml")), encoding="utf-8")

    code = main(["--base-ref", "main", "--head-ref", "pin", "--changes", str(changes)])

    assert code == 0


def test_pr_controlled_names_cannot_start_a_workflow_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changes = tmp_path / "changes"
    changes.write_text(name_status(("A", "evil\n::add-mask::x")), encoding="utf-8")

    main(["--base-ref", "main", "--head-ref", "h%0A", "--changes", str(changes)])

    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert "evil%0A::add-mask::x" in out
    assert "h%250A" in out
