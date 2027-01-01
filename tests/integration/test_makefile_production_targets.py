"""Where make targets run: production ones only in the main checkout, pnpm ones inside frontend/."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_TARGETS = ["compose-up", "compose-down", "host-update"]

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path]:
    """A main checkout holding this repo's Makefile, and a linked worktree of it."""
    main = tmp_path / "main"
    main.mkdir()
    shutil.copy(REPO_ROOT / "Makefile", main / "Makefile")
    _git(main, "init", "-q", "--initial-branch=main")
    _git(main, "config", "user.name", "Maintainer")
    _git(main, "config", "user.email", "maintainer@example.com")
    _git(main, "config", "commit.gpgsign", "false")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "Makefile")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "-b", "feature", str(linked))
    return main, linked


@pytest.fixture
def tool_log(tmp_path: Path) -> Path:
    """Put stand-ins for docker and uv first on PATH; each appends its argv to the log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "tools.log"
    for tool in ("docker", "uv"):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n', encoding="utf-8")
        stub.chmod(0o755)
    return log


def _make(directory: Path, target: str, tool_log: Path) -> subprocess.CompletedProcess[str]:
    path = f"{tool_log.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        ["make", "-C", str(directory), target],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": path},
    )


@pytest.mark.parametrize("target", PRODUCTION_TARGETS)
def test_linked_worktree_refuses_production_targets(
    checkouts: tuple[Path, Path], tool_log: Path, target: str
) -> None:
    _, linked = checkouts

    result = _make(linked, target, tool_log)

    assert result.returncode != 0
    assert "linked git worktree" in result.stderr
    assert not tool_log.exists()


@pytest.mark.parametrize("target", PRODUCTION_TARGETS)
def test_main_checkout_runs_production_targets(
    checkouts: tuple[Path, Path], tool_log: Path, target: str
) -> None:
    main, _ = checkouts

    result = _make(main, target, tool_log)

    assert result.returncode == 0, result.stderr
    assert tool_log.read_text(encoding="utf-8").strip()


@pytest.mark.parametrize(
    ("target", "script"),
    [("frontend", "dev"), ("frontend-test", "test"), ("frontend-build", "build")],
)
def test_frontend_targets_start_pnpm_where_corepack_reads_the_pinned_version(
    tool_log: Path, target: str, script: str
) -> None:
    pnpm = tool_log.parent / "bin" / "pnpm"
    pnpm.write_text(f'#!/bin/sh\necho "$(pwd -P) $*" >> "{tool_log}"\n', encoding="utf-8")
    pnpm.chmod(0o755)

    result = _make(REPO_ROOT, target, tool_log)

    assert result.returncode == 0, result.stderr
    assert tool_log.read_text(encoding="utf-8") == f"{REPO_ROOT / 'frontend'} run {script}\n"
