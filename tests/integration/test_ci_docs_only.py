"""Offline tests for scripts/ci_docs_only.sh, which lint-and-test runs on every pull request.

Each test builds a throwaway repository in tmp_path with a base commit and a head branch. The
wrapper must decide by the rule at the base commit, not by the head's copy, and a base without
the rule keeps the tests.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
WRAPPER = SCRIPTS / "ci_docs_only.sh"
RULE = SCRIPTS / "check_docs_only.py"
ALWAYS_DOCS = "print('docs_only=true')\n"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _git(repo, "config", "user.name", "Maintainer")
    _git(repo, "config", "user.email", "maintainer@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "scripts").mkdir()
    shutil.copy(WRAPPER, repo / "scripts" / WRAPPER.name)
    return repo


def _base(repo: Path, *, with_rule: bool = True) -> str:
    files = {"docs/guide.md": "# Guide\n", "src/app.py": ""}
    if with_rule:
        files["scripts/check_docs_only.py"] = RULE.read_text(encoding="utf-8")
    return _commit(repo, files)


def _head(repo: Path, files: dict[str, str]) -> str:
    _git(repo, "switch", "-q", "-c", "change")
    return _commit(repo, files)


def _decision(repo: Path, base: str, head: str) -> str:
    result = subprocess.run(
        [str(repo / "scripts" / WRAPPER.name), base, head],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_a_markdown_only_pr_is_docs_only(repo: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"docs/guide.md": "# Guide\n\nMore.\n"})

    assert _decision(repo, base, head) == "docs_only=true\n"


def test_a_pr_that_also_changes_code_is_not(repo: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"docs/guide.md": "# Guide\n\nMore.\n", "src/app.py": "x = 1\n"})

    assert _decision(repo, base, head) == "docs_only=false\n"


def test_a_file_renamed_to_markdown_counts_as_a_code_change(repo: Path) -> None:
    base = _base(repo)
    _git(repo, "switch", "-q", "-c", "change")
    _git(repo, "mv", "src/app.py", "src/app.md")
    _git(repo, "commit", "-q", "-m", "rename")

    assert _decision(repo, base, _git(repo, "rev-parse", "HEAD")) == "docs_only=false\n"


def test_only_what_the_pr_changed_since_it_left_the_base_branch_counts(repo: Path) -> None:
    fork_point = _base(repo)
    head = _head(repo, {"docs/guide.md": "# Guide\n\nMore.\n"})
    _git(repo, "switch", "-q", "dev")
    base = _commit(repo, {"src/app.py": "y = 2\n"})
    assert base != fork_point

    assert _decision(repo, base, head) == "docs_only=true\n"


def test_the_rule_is_read_from_the_base_commit(repo: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"scripts/check_docs_only.py": ALWAYS_DOCS})

    assert _decision(repo, base, head) == "docs_only=false\n"


def test_a_base_without_the_rule_keeps_the_tests(repo: Path) -> None:
    base = _base(repo, with_rule=False)
    head = _head(repo, {"docs/guide.md": "# Guide\n\nMore.\n"})

    assert _decision(repo, base, head) == "docs_only=false\n"
