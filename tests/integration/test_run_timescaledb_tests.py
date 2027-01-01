"""Offline tests for scripts/run_timescaledb_tests.sh, with stand-ins for docker and uv on PATH.

The stand-in for uv records the pytest command and writes the JUnit report a run would leave;
the one for docker records its calls. The real script runs in CI's timescaledb job.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "run_timescaledb_tests.sh"
PASSED = '<testsuites><testsuite><testcase name="a"/></testsuite></testsuites>'
SKIPPED = PASSED.replace("/></testsuite>", '><skipped type="pytest.skip"/></testcase></testsuite>')

DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$CALLS/docker"
if [[ "$1" == version && -n "${DAEMON_DOWN:-}" ]]; then echo "no daemon" >&2; exit 1; fi
if [[ "$1" == run && -n "${DOCKER_RUN_FAILS:-}" ]]; then exit 125; fi
if [[ "$1" == port ]]; then echo "127.0.0.1:54321"; fi
"""
UV = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$CALLS/uv"
printf '%s\\n' "$DATA_EXPLORER_TIMESCALE_URI" "$TIMESCALE_INTEGRATION_URI" > "$CALLS/uris"
for argument in "$@"; do
  if [[ "$argument" == --junitxml=* && -n "$REPORT" ]]; then
    echo "$REPORT" > "${argument#--junitxml=}"
  fi
done
exit "$PYTEST_STATUS"
"""


@pytest.fixture
def calls(tmp_path: Path) -> Path:
    for name, text in (("docker", DOCKER), ("uv", UV)):
        stand_in = tmp_path / "bin" / name
        stand_in.parent.mkdir(exist_ok=True)
        stand_in.write_text(text, encoding="utf-8")
        stand_in.chmod(0o755)
    calls = tmp_path / "calls"
    calls.mkdir()
    return calls


def _run(
    calls: Path, *args: str, report: str = PASSED, pytest_status: int = 0, **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [SCRIPT, *args],
        cwd=calls,
        env={
            "PATH": f"{calls.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "REPORT": report,
            "PYTEST_STATUS": str(pytest_status),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def _container_was_removed(calls: Path) -> bool:
    commands = (calls / "docker").read_text(encoding="utf-8").splitlines()
    run = next(command for command in commands if command.startswith("run "))
    name = run.split("--name ")[1].split()[0]
    return commands[-1] == f"rm -fv {name}"


def test_every_timescaledb_file_runs_with_both_variables_and_the_extra_arguments(
    calls: Path,
) -> None:
    result = _run(calls, "-k", "fetch_time")

    arguments = (calls / "uv").read_text(encoding="utf-8").splitlines()
    integration = REPO_ROOT / "tests" / "integration"
    expected = {
        str(path.relative_to(REPO_ROOT))
        for pattern in ("test_data_explorer_timescaledb*.py", "test_timescaledb_*.py")
        for path in integration.glob(pattern)
    }
    uri = "postgresql+psycopg2://postgres:postgres@127.0.0.1:54321/pagination_acceptance"
    assert result.returncode == 0, result.stderr
    assert {argument for argument in arguments if argument.endswith(".py")} == expected
    assert arguments[-2:] == ["-k", "fetch_time"]
    assert (calls / "uris").read_text(encoding="utf-8").splitlines() == [uri, uri]
    assert _container_was_removed(calls)


@pytest.mark.parametrize("report", [SKIPPED, ""], ids=["a test was skipped", "no report"])
def test_a_run_not_shown_to_be_free_of_skips_fails(calls: Path, report: str) -> None:
    result = _run(calls, report=report)

    assert result.returncode == 1
    assert "skipped" in result.stderr
    assert _container_was_removed(calls)


def test_a_failing_test_fails_the_script_and_still_removes_the_container(calls: Path) -> None:
    assert _run(calls, pytest_status=3).returncode == 3
    assert _container_was_removed(calls)


def test_a_container_that_does_not_start_is_still_removed(calls: Path) -> None:
    """``docker run`` can fail after it created the container, for example on a taken port."""
    assert _run(calls, DOCKER_RUN_FAILS="1").returncode == 125
    assert not (calls / "uv").exists()
    assert _container_was_removed(calls)


def test_a_daemon_that_does_not_answer_is_reported_with_the_way_to_start_it(calls: Path) -> None:
    result = _run(calls, DAEMON_DOWN="1")

    assert result.returncode == 1
    assert "no daemon" in result.stderr
    assert "(dockerd " in result.stderr
    assert (calls / "docker").read_text(encoding="utf-8").splitlines() == ["version"]
    assert not (calls / "uv").exists()
