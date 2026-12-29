"""Offline tests for scripts/compare_gate_reports.py, run as `make compare-reports` runs it.

Each test commits a base to a throwaway repository in tmp_path, holding a one-file shiro_mlops,
one task config and STAND_IN in place of the gate scenarios, then edits the working tree. The
stand-in keeps the command line and output file of tests/scenarios/gate_reports.py; the last test
runs one of the real scenarios on a copy of this checkout instead.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "compare_gate_reports.py"
SOURCE = "src/shiro_mlops/__init__.py"
TASK_CONFIG = "tasks/sample.toml"
SCENARIOS = "tests/scenarios/gate_reports.py"
DEADLINE_SECONDS = 20
STAND_IN = """
import argparse, json, os, sys, tomllib
from pathlib import Path
import shiro_mlops

parser = argparse.ArgumentParser()
parser.add_argument("--out", type=Path)
parser.add_argument("--every-hour", action="store_true")
parser.add_argument("--only", action="append")
parser.add_argument("--jobs", type=int)
args = parser.parse_args()
print("jobs", args.jobs, "threads", os.environ["OMP_NUM_THREADS"], os.environ["OPENBLAS_NUM_THREADS"])
if hasattr(shiro_mlops, "before_reports"):
    shiro_mlops.before_reports()
tasks_dir = Path(os.environ["REPO_ROOT"]) / "tasks"
report = {
    "verdict": shiro_mlops.VERDICT,
    "report": {"tolerance": tomllib.loads((tasks_dir / "sample.toml").read_text())["tolerance"]},
}
reports = {name: report for name in args.only or ["即時 / 負載曲線", "a | b"]}
args.out.write_text(json.dumps({
    "source": shiro_mlops.__file__,
    "tasks_dir": str(tasks_dir.absolute()),
    "origin_step_hours": 1 if args.every_hour else 5,
    "reports": reports,
}))
"""
PASSING = 'VERDICT = "passed"\n'
HANGING = """
import os, subprocess, time
from pathlib import Path

def before_reports():
    worker = subprocess.Popen(["sleep", "300"])
    marker = Path(PIDS_DIR, str(os.getpid()))
    marker.with_suffix(".tmp").write_text(f"{os.getpid()} {worker.pid}")
    marker.with_suffix(".tmp").rename(marker.with_suffix(".pids"))
    time.sleep(300)
"""
FAILING_ONCE_THE_OTHER_SIDE_HANGS = """
import os, sys, time
from pathlib import Path

def before_reports():
    while not list(Path(PIDS_DIR).glob("*.pids")):
        time.sleep(0.02)
    sys.exit("scenario exploded")
"""


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _commit(repo: Path, files: dict[str, str]) -> str:
    _write(repo, files)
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
    shutil.copy(SCRIPT, repo / "scripts" / SCRIPT.name)
    shutil.copy(REPO_ROOT / "Makefile", repo / "Makefile")
    return repo


@pytest.fixture
def base(repo: Path) -> str:
    return _commit(
        repo,
        {
            SOURCE: PASSING,
            TASK_CONFIG: "tolerance = 0.02\n",
            "tests/__init__.py": "",
            "tests/scenarios/__init__.py": "",
            SCENARIOS: STAND_IN,
        },
    )


@pytest.fixture
def temp_dir(tmp_path: Path) -> Path:
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    return temp_dir


@pytest.fixture
def pids_dir(tmp_path: Path) -> Path:
    pids_dir = tmp_path / "pids"
    pids_dir.mkdir()
    return pids_dir


@pytest.fixture
def start(repo: Path, temp_dir: Path) -> Callable[..., subprocess.Popen[str]]:
    def start(*args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(repo / "scripts" / SCRIPT.name), *args],
            # A caller's directory must not matter: the script finds the repo from its own path.
            cwd=temp_dir.parent,
            env=os.environ
            | {
                "TMPDIR": str(temp_dir),
                "CWA_LOCATION_ALLOWLIST": "a caller's setting that must not reach either side",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    return start


@pytest.fixture
def run(
    start: Callable[..., subprocess.Popen[str]],
) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        process = start(*args)
        try:
            stdout, stderr = process.communicate(timeout=DEADLINE_SECONDS)
        finally:
            process.kill()
        return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    return run


Run = Callable[..., subprocess.CompletedProcess[str]]
Start = Callable[..., subprocess.Popen[str]]


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + DEADLINE_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.02)


def _recording_in(pids_dir: Path, source: str) -> str:
    return f"PIDS_DIR = {str(pids_dir)!r}\n{source}"


def _recorded_pids(pids_dir: Path) -> list[str]:
    return [pid for file in pids_dir.glob("*.pids") for pid in file.read_text().split()]


def _is_running(pid: str) -> bool:
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _assert_failed_without_a_result(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stdout == ""


def test_an_unchanged_tree_is_identical_and_leaves_nothing_behind(
    repo: Path, base: str, run: Run, temp_dir: Path
) -> None:
    result = run("--base", base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "one origin every 5 hours" in result.stdout
    assert base in result.stdout
    assert "Scenarios: 2, values compared: 4, differences: 0" in result.stdout
    assert '| `即時 / 負載曲線` | `"passed"` | `"passed"` | 0 |' in result.stdout
    assert list(temp_dir.iterdir()) == []
    assert _git(repo, "status", "--porcelain", "--ignored") == ""
    assert _git(repo, "worktree", "list").count("\n") == 0


def test_each_side_runs_its_own_source_and_uncommitted_changes_count(
    repo: Path, base: str, run: Run, temp_dir: Path
) -> None:
    _write(repo, {SOURCE: 'VERDICT = "failed"\n'})

    result = run("--base", base, "--only", "a | b")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "uncommitted changes" in result.stdout
    assert "Scenarios: 1, values compared: 2, differences: 1" in result.stdout
    assert '| `a \\| b` | `"passed"` | `"failed"` | 1 |' in result.stdout
    assert '| `a \\| b` | `verdict` | `"passed"` | `"failed"` |' in result.stdout
    assert list(temp_dir.iterdir()) == []


def test_each_side_reads_its_own_task_config(repo: Path, base: str, run: Run) -> None:
    _write(repo, {TASK_CONFIG: "tolerance = 0.05\n"})

    result = run("--base", base)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "| `a \\| b` | `report.tolerance` | `0.02` | `0.05` |" in result.stdout


def test_a_committed_change_is_compared_with_an_earlier_base(
    repo: Path, base: str, run: Run
) -> None:
    head = _commit(repo, {SOURCE: 'VERDICT = "failed"\n'})

    assert run("--base", base[:10]).returncode == 1
    assert run("--base", head).returncode == 0


def test_every_hour_mode_reaches_both_sides_and_is_named_in_the_output(base: str, run: Run) -> None:
    result = run("--base", base, "--every-hour")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "one origin every hour" in result.stdout


def test_each_side_gets_half_the_cpus_and_one_maths_thread_per_process(base: str, run: Run) -> None:
    result = run("--base", base)

    jobs = dict(re.findall(r"\[(base|current)\] jobs (\d+) threads 1 1\n", result.stderr))
    assert jobs.keys() == {"base", "current"}
    assert jobs["base"] == jobs["current"]
    assert 1 <= int(jobs["base"]) and 2 * int(jobs["base"]) <= max(2, os.cpu_count() or 1)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ((), "--base"),
        (("--base", ""), "empty"),
        (("--base", "no-such-commit"), "no-such-commit"),
        (("--base=--all",), "--all"),
        (("--base", "HEAD:tasks"), "HEAD:tasks"),
    ],
)
def test_a_missing_or_invalid_base_fails_before_anything_runs(
    base: str, run: Run, temp_dir: Path, args: tuple[str, ...], reason: str
) -> None:
    result = run(*args)

    _assert_failed_without_a_result(result)
    assert reason in result.stderr
    assert "[base]" not in result.stderr
    assert list(temp_dir.iterdir()) == []


@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_make_without_a_base_fails_at_once_with_the_usage(repo: Path) -> None:
    result = subprocess.run(
        ["make", "-C", str(repo), "compare-reports", "BASE="],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "make compare-reports BASE=<commit>" in result.stderr


@pytest.mark.parametrize("failing", ["base", "current"])
def test_one_failing_side_stops_the_other_and_shows_its_output(
    repo: Path, base: str, run: Run, temp_dir: Path, pids_dir: Path, failing: str
) -> None:
    sources = {"base": HANGING, "current": HANGING}
    sources[failing] = FAILING_ONCE_THE_OTHER_SIDE_HANGS
    sources = {side: _recording_in(pids_dir, source) for side, source in sources.items()}
    failing_base = _commit(repo, {SOURCE: sources["base"]})
    _write(repo, {SOURCE: sources["current"]})

    result = run("--base", failing_base)

    _assert_failed_without_a_result(result)
    assert f"[{failing}] scenario exploded" in result.stderr
    assert f"the {failing} side failed" in result.stderr
    pids = _recorded_pids(pids_dir)
    assert len(pids) == 2
    _wait_until(lambda: not any(_is_running(pid) for pid in pids))
    assert list(temp_dir.iterdir()) == []


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_interrupting_stops_both_sides_and_cleans_up(
    repo: Path,
    base: str,
    start: Start,
    temp_dir: Path,
    pids_dir: Path,
    stop_signal: signal.Signals,
) -> None:
    hanging = _commit(repo, {SOURCE: _recording_in(pids_dir, HANGING)})
    process = start("--base", hanging)
    try:
        _wait_until(lambda: len(_recorded_pids(pids_dir)) == 4)
        process.send_signal(stop_signal)
        stdout, stderr = process.communicate(timeout=DEADLINE_SECONDS)
    finally:
        process.kill()

    assert process.returncode == 2, stderr
    assert stdout == ""
    assert "Traceback" not in stderr
    _wait_until(lambda: not any(_is_running(pid) for pid in _recorded_pids(pids_dir)))
    assert list(temp_dir.iterdir()) == []


def test_a_base_without_the_package_fails_instead_of_running_the_installed_one(
    repo: Path, base: str, run: Run
) -> None:
    _git(repo, "rm", "-q", "-r", "src")
    without_source = _commit(repo, {})
    _write(repo, {SOURCE: PASSING, SCENARIOS: STAND_IN.replace("shiro_mlops.VERDICT", "'passed'")})

    result = run("--base", without_source)

    _assert_failed_without_a_result(result)
    assert "the base side loaded" in result.stderr


@pytest.mark.parametrize(
    ("contract", "broken", "reason"),
    [
        ('os.environ["REPO_ROOT"]', "Path(__file__).parents[2]", "the base side loaded"),
        ('args.only or ["即時 / 負載曲線", "a | b"]', "[]", "no scenarios"),
        ("args.only or [", '[shiro_mlops.VERDICT] + ["x"] or [', "one side only"),
        ('"reports": reports', '"report": reports', "KeyError"),
    ],
    ids=["shared task config", "no scenarios", "scenario missing", "bad file"],
)
def test_runs_that_cannot_be_compared_are_failures_not_results(
    repo: Path, base: str, run: Run, temp_dir: Path, contract: str, broken: str, reason: str
) -> None:
    assert contract in STAND_IN
    _write(repo, {SOURCE: 'VERDICT = "undecided"\n', SCENARIOS: STAND_IN.replace(contract, broken)})

    result = run("--base", base)

    _assert_failed_without_a_result(result)
    assert reason in result.stderr
    assert list(temp_dir.iterdir()) == []


OTHER_TAIPEI_STATION = (
    'CWA_LOCATION_ALLOWLIST={"Taipei": {"station_id": "C0A980", "geocode": "63000030"},'
    ' "Taichung": {"station_id": "467490", "geocode": "66000000"},'
    ' "Kaohsiung": {"station_id": "467441", "geocode": "64000000"}}\n'
)


def test_the_real_scenarios_show_a_changed_task_config_whatever_the_callers_settings(
    repo: Path, run: Run
) -> None:
    """The gate tolerance of ``tasks/*.toml`` ends up in the verdict row of the scenarios it judges.

    Were the location override read, from the environment or ``.env``, the scenario would lack
    weather at every origin and be ``inconclusive`` whatever the gate does.
    """
    for path in ("src", "tasks", "tests/scenarios", "tests/fixtures/artifacts"):
        shutil.copytree(REPO_ROOT / path, repo / path, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(REPO_ROOT / "tests" / "observations.py", repo / "tests")
    base = _commit(repo, {"tests/__init__.py": ""})
    config = "tasks/dynamic_horizon_forecast.toml"
    shipped = (repo / config).read_text(encoding="utf-8")
    assert "\ntolerance = 0.05\n" in shipped
    _write(
        repo,
        {
            config: shipped.replace("\ntolerance = 0.05\n", "\ntolerance = 0.42\n"),
            ".env": OTHER_TAIPEI_STATION,
        },
    )
    scenario = "即時 / 負載曲線 / naive / platform"

    result = run("--base", base, "--only", scenario)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f'| `{scenario}` | `"passed"` | `"passed"` |' in result.stdout
    assert f"| `{scenario}` | `tolerance` | `0.05` | `0.42` |" in result.stdout
