"""Host-side smoke checks of the deployment checkout, against throwaway git repositories."""

import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.worktree_update_store import (
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.deployment.host_check import HostCheckStatus, run_host_checks


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=os.environ
    )
    return result.stdout.strip()


def _commit(repo: Path, path: str, content: str) -> str:
    (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def host(tmp_path: Path) -> Path:
    """A deployment checkout on main, cloned from a remote whose main it matches."""
    upstream = tmp_path / "upstream"
    _git(tmp_path, "init", "-q", "--initial-branch=main", str(upstream))
    _git(upstream, "config", "user.name", "Maintainer")
    _git(upstream, "config", "user.email", "maintainer@example.com")
    _git(upstream, "config", "commit.gpgsign", "false")
    _commit(upstream, "app.py", "V = 1\n")
    host = tmp_path / "host"
    _git(tmp_path, "clone", "-q", "--branch", "main", str(upstream), str(host))
    _git(host, "config", "user.name", "Host")
    _git(host, "config", "user.email", "host@example.com")
    _git(host, "config", "commit.gpgsign", "false")
    return host


def _record(engine: Engine, commit: str) -> None:
    WorktreeUpdateStore(engine).append(
        WorktreeUpdate(
            from_commit=commit,
            to_commit=commit,
            target_commit=commit,
            method=None,
            outcome=UpdateOutcome.UP_TO_DATE,
            forced=False,
            detail="",
            updated_at=datetime(2026, 12, 1, 10, 0),
        )
    )


def _statuses(directory: Path, engine: Engine) -> dict[str, HostCheckStatus]:
    results = run_host_checks(GitCheckout(directory), WorktreeUpdateStore(engine))
    return {result.name: result.status for result in results}


def test_recorded_clean_checkout_at_the_release_tip_passes(
    host: Path, sqlite_engine: Engine
) -> None:
    _record(sqlite_engine, _git(host, "rev-parse", "HEAD"))

    statuses = _statuses(host, sqlite_engine)

    assert set(statuses.values()) == {HostCheckStatus.PASS}


def test_checkout_off_the_release_branch_fails(host: Path, sqlite_engine: Engine) -> None:
    _record(sqlite_engine, _git(host, "rev-parse", "HEAD"))
    _git(host, "checkout", "-q", "-b", "dev")

    assert _statuses(host, sqlite_engine)["release branch"] == HostCheckStatus.FAIL


def test_uncommitted_changes_fail(host: Path, sqlite_engine: Engine) -> None:
    _record(sqlite_engine, _git(host, "rev-parse", "HEAD"))
    (host / "app.py").write_text("V = 'edited on the host'\n", encoding="utf-8")

    assert _statuses(host, sqlite_engine)["uncommitted changes"] == HostCheckStatus.FAIL


@pytest.mark.parametrize("recorded", [True, False], ids=["other commit", "no record"])
def test_head_other_than_the_recorded_commit_fails(
    host: Path, sqlite_engine: Engine, recorded: bool
) -> None:
    if recorded:
        _record(sqlite_engine, _git(host, "rev-parse", "HEAD"))
    _commit(host, "app.py", "V = 'committed on the host'\n")

    assert _statuses(host, sqlite_engine)["recorded commit"] == HostCheckStatus.FAIL


def test_checkout_behind_the_release_branch_warns(host: Path, sqlite_engine: Engine) -> None:
    head = _git(host, "rev-parse", "HEAD")
    _record(sqlite_engine, head)
    _commit(host, "app.py", "V = 2\n")
    _git(host, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(host, "reset", "-q", "--hard", head)

    statuses = _statuses(host, sqlite_engine)

    assert statuses["behind release"] == HostCheckStatus.WARNING
    assert HostCheckStatus.FAIL not in statuses.values()


def test_checks_look_at_the_main_checkout_from_a_linked_worktree(
    host: Path, sqlite_engine: Engine, tmp_path: Path
) -> None:
    _record(sqlite_engine, _git(host, "rev-parse", "HEAD"))
    linked = tmp_path / "linked"
    _git(host, "worktree", "add", "-q", "-b", "feature", str(linked))
    (linked / "app.py").write_text("V = 'work in progress'\n", encoding="utf-8")

    statuses = _statuses(linked, sqlite_engine)

    assert set(statuses.values()) == {HostCheckStatus.PASS}
