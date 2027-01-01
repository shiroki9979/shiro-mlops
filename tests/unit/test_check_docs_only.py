"""Offline tests for scripts/check_docs_only.py, which lets a Markdown-only PR skip pytest."""

from __future__ import annotations

from pathlib import Path

import pytest
from check_docs_only import changes_only_docs, main


def name_status(*changes: tuple[str, str]) -> str:
    return "".join(f"{status}\0{path}\0" for status, path in changes)


@pytest.mark.parametrize(
    "changes",
    [
        [("M", "docs/agents/issue-tracker.md")],
        [("A", "docs/research/2026-12-31-report.md"), ("M", "AGENTS.md"), ("D", "docs/old.md")],
        [("M", "lab/2026-11-08-dhf-hyperparameter-search/REPORT.md")],
        [("M", "frontend/README.md")],
    ],
    ids=["one-doc", "added-modified-deleted", "lab-report", "nested-readme"],
)
def test_a_pr_that_touches_only_markdown_is_docs_only(changes: list[tuple[str, str]]) -> None:
    assert changes_only_docs(name_status(*changes))


@pytest.mark.parametrize(
    "changes",
    [
        [("M", "docs/reference/ml-tasks.md"), ("M", "src/shiro_mlops/ml_tasks/runner.py")],
        [("A", "docs/guide.md"), ("D", "scripts/old_tool.py")],
        [("M", "README.md")],
        [("M", "docs/diagram.svg")],
        [("M", ".github/workflows/ci.yml")],
        [],
    ],
    ids=["doc-and-code", "deleted-code", "packaged-readme", "other-asset", "workflow", "empty"],
)
def test_any_other_change_keeps_the_tests(changes: list[tuple[str, str]]) -> None:
    assert not changes_only_docs(name_status(*changes))


@pytest.mark.parametrize(
    ("changes", "line"),
    [
        ([("M", "docs/a.md")], "docs_only=true\n"),
        ([("M", "docs/a.md"), ("M", "Makefile")], "docs_only=false\n"),
    ],
    ids=["docs", "mixed"],
)
def test_the_decision_is_printed_as_a_step_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: list[tuple[str, str]],
    line: str,
) -> None:
    listing = tmp_path / "changes"
    listing.write_text(name_status(*changes), encoding="utf-8")

    assert main(["--changes", str(listing)]) == 0

    assert capsys.readouterr().out == line
