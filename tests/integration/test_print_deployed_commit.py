"""Offline tests for scripts/print_deployed_commit.sh, the SSH forced command on the host."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "print_deployed_commit.sh"


def _git(directory: Path, *args: str) -> str:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    return subprocess.run(
        ["git", "-C", str(directory), *identity, *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    directory = tmp_path / "checkout"
    directory.mkdir()
    _git(directory, "init", "--quiet")
    _git(directory, "commit", "--quiet", "--allow-empty", "--message", "release")
    return directory


def _run(*args: str, requested: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "SSH_ORIGINAL_COMMAND"}
    if requested is not None:
        env["SSH_ORIGINAL_COMMAND"] = requested
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, check=False
    )


def test_prints_only_the_commit_the_checkout_is_on(checkout: Path) -> None:
    result = _run(str(checkout))

    assert result.returncode == 0
    assert result.stdout == _git(checkout, "rev-parse", "HEAD")
    assert result.stderr == ""


@pytest.mark.parametrize("requested", ["id", "rev-parse HEAD~1", "$(touch ran)", "; touch ran"])
def test_the_command_the_client_asks_for_changes_nothing(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: str
) -> None:
    monkeypatch.chdir(tmp_path)

    result = _run(str(checkout), requested=requested)

    assert result.returncode == 0
    assert result.stdout == _git(checkout, "rev-parse", "HEAD")
    assert not (tmp_path / "ran").exists()


def test_a_failure_does_not_name_the_hosts_path(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    result = _run(str(missing))

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Cannot read the deployed commit.\n"


def test_refuses_to_run_without_exactly_one_checkout(checkout: Path) -> None:
    assert _run().returncode == 2
    assert _run(str(checkout), "extra").returncode == 2
