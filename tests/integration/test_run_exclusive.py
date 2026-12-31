"""Offline tests for scripts/run_exclusive.py, the machine-wide lock `make test` runs under.

Each test runs the script in a subprocess, as the Makefile does, against a lock file in tmp_path.
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "run_exclusive.py"


def _start(lock: Path, *command: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(SCRIPT), str(lock), "--", *command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_the_command_runs_and_its_exit_code_is_returned(tmp_path: Path) -> None:
    run = _start(tmp_path / "test.lock", sys.executable, "-c", "raise SystemExit(3)")

    run.communicate(timeout=30)

    assert run.returncode == 3


def test_a_second_run_waits_until_the_first_releases_the_lock(tmp_path: Path) -> None:
    lock = tmp_path / "test.lock"
    marker = tmp_path / "ran"
    with lock.open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        run = _start(lock, sys.executable, "-c", f"open({str(marker)!r}, 'w').close()")
        time.sleep(1)
        ran_while_held = marker.exists()
        fcntl.flock(holder, fcntl.LOCK_UN)
    _, stderr = run.communicate(timeout=30)

    assert not ran_while_held
    assert marker.exists()
    assert run.returncode == 0
    assert "waiting" in stderr


def test_a_run_without_a_command_is_a_usage_error(tmp_path: Path) -> None:
    run = _start(tmp_path / "test.lock")

    _, stderr = run.communicate(timeout=30)

    assert run.returncode == 2
    assert "command" in stderr
