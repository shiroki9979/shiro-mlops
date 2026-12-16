"""Offline tests for scripts/check_published_compat.sh, the cross-release Forecast View check.

Each test copies the script into a shallow clone of a throwaway origin built in tmp_path, as
CI's checkout is, and puts a stub `pnpm` on PATH that records what Vitest would have read.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_published_compat.sh"
FIXTURES_DIR = "tests/fixtures/published"
STUB_PNPM = """#!/usr/bin/env bash
{
  echo "cwd=$PWD"
  echo "args=$*"
  echo "dir=$PREVIOUS_PUBLISHED_DIR"
  (cd "$PREVIOUS_PUBLISHED_DIR" && find . -type f | sort)
} > "$STUB_PNPM_LOG"
exit "${STUB_PNPM_EXIT:-0}"
"""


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
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Exporter")
    _git(repo, "config", "user.email", "exporter@example.com")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _checkout(tmp_path: Path, origin: Path) -> Path:
    checkout = tmp_path / "checkout"
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", f"file://{origin}", str(checkout)],
        check=True,
        capture_output=True,
    )
    (checkout / "scripts").mkdir(exist_ok=True)
    shutil.copy(SCRIPT, checkout / "scripts" / SCRIPT.name)
    (checkout / "frontend" / "apps" / "forecast-view").mkdir(parents=True)
    return checkout


def _run(
    tmp_path: Path, checkout: Path, *args: str, pnpm_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    pnpm = bin_dir / "pnpm"
    pnpm.write_text(STUB_PNPM, encoding="utf-8")
    pnpm.chmod(0o755)
    log = tmp_path / "pnpm.log"
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_PNPM_LOG": str(log),
        "STUB_PNPM_EXIT": str(pnpm_exit),
    }
    result = subprocess.run(
        ["bash", str(checkout / "scripts" / SCRIPT.name), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if not log.exists():
        return result, {}, []
    lines = log.read_text(encoding="utf-8").splitlines()
    fields = dict(line.split("=", 1) for line in lines if "=" in line)
    return result, fields, [line for line in lines if line.startswith("./")]


def test_the_base_fixtures_are_read_by_the_compat_test_and_then_removed(
    tmp_path: Path, origin: Path
) -> None:
    base = _commit(
        origin, {f"{FIXTURES_DIR}/a.json": "{}", f"{FIXTURES_DIR}/b.json": "{}", "README": ""}
    )
    checkout = _checkout(tmp_path, origin)

    result, pnpm, files = _run(tmp_path, checkout, base)

    assert result.returncode == 0, result.stderr
    assert pnpm["cwd"] == str(checkout / "frontend" / "apps" / "forecast-view")
    assert pnpm["args"] == "exec vitest run tests/unit/published-compat.test.ts"
    assert files == ["./a.json", "./b.json"]
    assert not Path(pnpm["dir"]).exists()


def test_a_base_the_shallow_clone_lacks_is_fetched_from_origin(
    tmp_path: Path, origin: Path
) -> None:
    base = _commit(origin, {f"{FIXTURES_DIR}/old.json": "{}"})
    _commit(origin, {f"{FIXTURES_DIR}/new.json": "{}"})
    checkout = _checkout(tmp_path, origin)

    result, _, files = _run(tmp_path, checkout, base)

    assert result.returncode == 0, result.stderr
    assert f"Fetching {base} from origin" in result.stderr
    assert files == ["./old.json"]


def test_a_failing_compat_test_fails_the_check(tmp_path: Path, origin: Path) -> None:
    base = _commit(origin, {f"{FIXTURES_DIR}/a.json": "{}"})
    checkout = _checkout(tmp_path, origin)

    result, _, _ = _run(tmp_path, checkout, base, pnpm_exit=1)

    assert result.returncode == 1
    assert "passed" not in result.stdout


def test_a_base_without_published_fixtures_is_skipped_without_running_vitest(
    tmp_path: Path, origin: Path
) -> None:
    base = _commit(origin, {"README": ""})
    checkout = _checkout(tmp_path, origin)

    result, pnpm, _ = _run(tmp_path, checkout, base)

    assert result.returncode == 0
    assert f"has no {FIXTURES_DIR}/" in result.stdout
    assert "skipped" in result.stdout
    assert pnpm == {}


@pytest.mark.parametrize("args", [(), ("",), ("main", "extra")])
def test_rejects_anything_but_one_base_ref(
    tmp_path: Path, origin: Path, args: tuple[str, ...]
) -> None:
    _commit(origin, {f"{FIXTURES_DIR}/a.json": "{}"})
    checkout = _checkout(tmp_path, origin)

    result, pnpm, _ = _run(tmp_path, checkout, *args)

    assert result.returncode == 2
    assert "Usage:" in result.stderr
    assert pnpm == {}
