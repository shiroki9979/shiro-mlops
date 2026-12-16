"""Offline tests for scripts/ci_branch_flow.sh, the wrapper Branch Flow runs on PRs into main.

Each test builds a throwaway repository in tmp_path whose base commit carries this repo's
scripts/check_branch_flow.py, as main does, and a head branch with the PR's changes. The
wrapper must judge the head by the rule at the base commit, not by the head's copy.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
WRAPPER = SCRIPTS / "ci_branch_flow.sh"
RULE = SCRIPTS / "check_branch_flow.py"
ALWAYS_PASS = "import sys\nprint('loosened rule')\nsys.exit(0)\n"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    """Write each file, or delete it when its text is ``None``, and commit; return the SHA."""
    for path, text in files.items():
        target = repo / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Maintainer")
    _git(repo, "config", "user.email", "maintainer@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "scripts").mkdir()
    shutil.copy(WRAPPER, repo / "scripts" / WRAPPER.name)
    return repo


def _base(repo: Path, *, with_rule: bool = True) -> str:
    files: dict[str, str | None] = {
        "serving/sample_task.toml": "auto_train = true\n",
        "src/app.py": "",
    }
    if with_rule:
        files["scripts/check_branch_flow.py"] = RULE.read_text(encoding="utf-8")
    return _commit(repo, files)


def _head(repo: Path, files: dict[str, str | None]) -> str:
    _git(repo, "switch", "-q", "-c", "stop-loss")
    return _commit(repo, files)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / "scripts" / WRAPPER.name), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_pr_changing_only_desired_states_passes(repo: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"serving/sample_task.toml": "auto_train = false\n"})

    result = _run(repo, "main", "owner:stop-loss", base, head)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PR owner:stop-loss -> main follows the branch flow" in result.stdout


def test_a_pr_changing_code_is_blocked(repo: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"serving/sample_task.toml": "auto_train = false\n", "src/app.py": "x"})

    result = _run(repo, "main", "owner:stop-loss", base, head)

    assert result.returncode == 1
    assert "::error title=Wrong PR base branch::" in result.stdout
    assert "src/app.py" in result.stdout


def test_the_rule_comes_from_the_base_not_from_the_pr(repo: Path) -> None:
    """A PR that loosens scripts/check_branch_flow.py is still judged by the base's copy."""
    base = _base(repo)
    head = _head(repo, {"scripts/check_branch_flow.py": ALWAYS_PASS, "src/app.py": "x"})

    result = _run(repo, "main", "owner:stop-loss", base, head)

    assert result.returncode == 1
    assert "loosened rule" not in result.stdout
    assert "scripts/check_branch_flow.py" in result.stdout


def test_a_base_without_the_rule_blocks_every_pr_but_a_release(repo: Path) -> None:
    base = _base(repo, with_rule=False)
    head = _head(repo, {"serving/sample_task.toml": "auto_train = false\n"})

    result = _run(repo, "main", "owner:stop-loss", base, head)

    assert result.returncode == 1
    assert "has no scripts/check_branch_flow.py" in result.stdout


def test_branch_names_are_data_not_commands(repo: Path, tmp_path: Path) -> None:
    base = _base(repo)
    head = _head(repo, {"serving/sample_task.toml": "auto_train = false\n"})
    marker = tmp_path / "pwned"

    result = _run(repo, "main", f'owner:x"; touch {marker}; echo "$(touch {marker})', base, head)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists()


@pytest.mark.parametrize("args", [(), ("main", "owner:x", "a"), ("main", "owner:x", "a", "b", "c")])
def test_rejects_anything_but_four_arguments(repo: Path, args: tuple[str, ...]) -> None:
    result = _run(repo, *args)

    assert result.returncode == 2
    assert "Usage:" in result.stderr
