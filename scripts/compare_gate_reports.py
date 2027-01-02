"""Compare evaluation gate reports between a base commit and the current working tree.

Runs the gate scenarios of tests/scenarios/gate_reports.py twice at the same time, once with the
base commit's src/ and tasks/ and once with this checkout's, uncommitted changes included. Then
prints, as Markdown for a PR, both verdicts of every scenario and every value that differs.
Values are compared exactly, floats bit for bit; a field on one side only is a difference.

Usage:
    make compare-reports BASE=<commit> [ARGS="--every-hour"]
    uv run python scripts/compare_gate_reports.py --base <commit> [--every-hour] [--only <name>]...

Exit code: 0 when the reports are identical, 1 when they differ, 2 when the comparison could not
be made, such as an invalid base or a scenario that did not finish. Call the script directly to
tell them apart: make prints the code as "Error 1" or "Error 2" and exits with 2 for both.

Limitation: both sides run this checkout's scenarios, so a base without a name they import cannot
run them, which is an execution failure. Older bases are not supported. Both also run in this
checkout's virtual environment, so a change made by uv.lock alone does not show.

A base that still has ``shiro_mlops.tasks`` and not ``ml_tasks`` gets a temporary import alias in
the comparison process only, so this tree's scenarios can load the same modules. The alias is not
a re-export package in ``src/``.

This is deliberately not a CI check: a PR that changes gate behaviour on purpose always differs.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_MODULE = "tests.scenarios.gate_reports"
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
POLL_SECONDS = 0.1
EXIT_GRACE_SECONDS = 1.0
INHERITED_VARIABLES = ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
IDENTICAL, DIFFERENT, FAILED = 0, 1, 2

FieldPath = tuple[str | int, ...]


class Missing(Enum):
    """Stands for a field one side does not have, which null cannot: null is a value."""

    MISSING = "missing"


MISSING = Missing.MISSING


class ExecutionFailedError(Exception):
    """The two sides could not be compared; the message says why."""


@dataclass(frozen=True)
class Difference:
    scenario: str
    path: FieldPath
    before: object
    after: object


@dataclass(frozen=True)
class Comparison:
    scenarios: int
    values: int
    differences: tuple[Difference, ...]


def compare_reports(before: Mapping[str, object], after: Mapping[str, object]) -> Comparison:
    """Compare two mappings of scenario name to report, as ``json.loads`` returns them.

    Raises ``ExecutionFailedError`` when a scenario is on one side only or there are none.
    """
    _require_same_scenarios(before, after)
    values = 0
    differences: list[Difference] = []
    for scenario, report in before.items():
        old, new = dict(_leaves(report)), dict(_leaves(after[scenario]))
        paths = dict.fromkeys([*old, *new])
        values += len(paths)
        differences += [
            Difference(scenario, path, old.get(path, MISSING), new.get(path, MISSING))
            for path in paths
            if not _identical(old.get(path, MISSING), new.get(path, MISSING))
        ]
    return Comparison(len(before), values, tuple(differences))


def _require_same_scenarios(before: Mapping[str, object], after: Mapping[str, object]) -> None:
    if one_sided := sorted(before.keys() ^ after.keys()):
        raise ExecutionFailedError(f"scenarios on one side only: {', '.join(one_sided)}")
    if not before:
        raise ExecutionFailedError("no scenarios ran, so nothing was compared")


def _leaves(value: object, path: FieldPath = ()) -> Iterator[tuple[FieldPath, object]]:
    """Every value that holds no other, by path; an empty object or list is itself a value."""
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _leaves(item, (*path, key))
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from _leaves(item, (*path, index))
    else:
        yield path, value


def _identical(before: object, after: object) -> bool:
    if type(before) is not type(after):
        return False
    # WHY-NOT(float): == calls 0.0 and -0.0 equal and NaN unequal to itself; repr round-trips
    # every float exactly and tells the zeros apart.
    if isinstance(before, float):
        return repr(before) == repr(after)
    return before == after


def field_path(path: FieldPath) -> str:
    """Write a path as ``report.segments[3].wape``; other keys as ``["a.b"]``."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        elif part.isidentifier():
            text += f".{part}"
        else:
            text += f"[{json.dumps(part, ensure_ascii=False)}]"
    return text.removeprefix(".")


@dataclass(frozen=True)
class SideResult:
    """What one side's scenario run wrote, with the code and task configs it says it used."""

    name: str
    source: Path
    tasks_dir: Path
    origin_step_hours: int
    reports: Mapping[str, Mapping[str, object]]

    @classmethod
    def read(cls, name: str, path: Path) -> SideResult:
        written = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            name=name,
            source=Path(written["source"]),
            tasks_dir=Path(written["tasks_dir"]),
            origin_step_hours=written["origin_step_hours"],
            reports=written["reports"],
        )

    def require_own_tree(self, tree: Path) -> None:
        for loaded, expected in ((self.source, tree / "src"), (self.tasks_dir, tree / "tasks")):
            if not loaded.resolve().is_relative_to(expected.resolve()):
                raise ExecutionFailedError(
                    f"the {self.name} side loaded {loaded}, which is not in {expected}"
                )


class ScenarioRun:
    """One side's scenarios, running in their own process group with their output in a log."""

    def __init__(self, name: str, tree: Path, work_dir: Path, options: Sequence[str]) -> None:
        self.name = name
        self.tree = tree
        self.out = work_dir / f"{name}.json"
        log = work_dir / f"{name}.log"
        temp_dir = work_dir / f"{name}-tmp"
        temp_dir.mkdir()
        # WHY-NOT(REPO_ROOT): the source path alone is not enough. Task configs are read relative
        # to the working directory unless REPO_ROOT says otherwise, so the base side would read
        # this checkout's and a changed config would never show as a difference.
        # WHY-NOT(INHERITED_VARIABLES): the caller's other variables, like the .env a run from the
        # repo root would read, can override settings. A CWA_LOCATION_ALLOWLIST without the
        # scenarios' station leaves every origin without weather, so both sides score nothing and
        # a changed gate looks identical.
        pythonpath = [str(tree / "src"), str(REPO_ROOT)]
        alias_dir = _alias_renamed_ml_tasks(tree, work_dir, name)
        if alias_dir is not None:
            pythonpath.insert(0, str(alias_dir))
        env = {name: os.environ[name] for name in INHERITED_VARIABLES if name in os.environ} | {
            "REPO_ROOT": str(tree),
            "PYTHONPATH": os.pathsep.join(pythonpath),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "TMPDIR": str(temp_dir),
        }
        command = [sys.executable, "-m", SCENARIOS_MODULE, "--out", str(self.out), *options]
        with log.open("wb") as output:
            # WHY-NOT(start_new_session): the scenarios start worker processes, and only a group
            # of their own lets stop() reach those as well as the process started here.
            self._process = subprocess.Popen(
                command,
                cwd=work_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self._log = log.open("rb")
        self._partial_line = b""

    def poll(self) -> int | None:
        """The exit code, or None while running; new output goes to stderr, marked by side."""
        exit_code = self._process.poll()
        *lines, self._partial_line = (self._partial_line + self._log.read()).split(b"\n")
        if exit_code is not None and self._partial_line:
            lines.append(self._partial_line)
            self._partial_line = b""
        for line in lines:
            print(f"[{self.name}] {line.decode(errors='replace')}", file=sys.stderr)
        return exit_code

    def stop(self) -> None:
        """Kill whatever is left of the process group; wait up to a second for it to be gone."""
        self._log.close()
        deadline = time.monotonic() + EXIT_GRACE_SECONDS
        while _kill_group(self._process.pid) and time.monotonic() < deadline:
            self._process.poll()
            time.sleep(0.01)


def _kill_group(group: int) -> bool:
    """Kill every process in the group; False when none is left."""
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        base_commit = _resolve_commit(args.base)
        current_tree = _describe_current_tree()
        base, current = _run_both_sides(base_commit, args.every_hour, args.only)
        comparison = compare_reports(base.reports, current.reports)
        print(_markdown(base_commit, current_tree, base, current, comparison))
        sys.stdout.flush()
    except ExecutionFailedError as error:
        print(f"Comparison failed: {error}", file=sys.stderr)
        return FAILED
    # WHY-NOT(Exception): an uncaught exception exits with 1, which here means "differences".
    except Exception:
        traceback.print_exc()
        return FAILED
    return DIFFERENT if comparison.differences else IDENTICAL


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base", required=True, metavar="COMMIT", help="commit to compare with")
    parser.add_argument(
        "--every-hour",
        action="store_true",
        help="evaluate at every hourly origin instead of one every 5 hours; takes several times longer",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="NAME",
        help="run only this scenario; repeat for more",
    )
    args = parser.parse_args(argv)
    if not args.base.strip():
        parser.error("--base is empty; name the commit to compare with")
    return args


def _resolve_commit(base: str) -> str:
    resolved = _git(
        "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}", check=False
    )
    if resolved.returncode != 0:
        raise ExecutionFailedError(f"base {base!r} is not a commit in this repository")
    return resolved.stdout.strip()


def _describe_current_tree() -> str:
    head = _git("rev-parse", "HEAD").stdout.strip()
    changed = _git("--no-optional-locks", "status", "--porcelain").stdout
    return f"`{head}`, {'with' if changed else 'no'} uncommitted changes"


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    )
    if check and result.returncode != 0:
        raise ExecutionFailedError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _run_both_sides(
    base_commit: str, every_hour: bool, only: Sequence[str]
) -> tuple[SideResult, SideResult]:
    jobs = max(1, (os.cpu_count() or 1) // 2)
    options = ["--jobs", str(jobs), *(["--every-hour"] if every_hour else [])]
    options += [f"--only={name}" for name in only]
    with (
        _noting_stop_signals() as received,
        tempfile.TemporaryDirectory(prefix="gate-reports-") as created,
    ):
        work_dir = Path(created).resolve()
        base_tree = work_dir / "base-tree"
        _extract(base_commit, base_tree, archive=work_dir / "base.tar")
        runs: list[ScenarioRun] = []
        try:
            for name, tree in (("base", base_tree), ("current", REPO_ROOT)):
                runs.append(ScenarioRun(name, tree, work_dir, options))
            _wait_for_all(runs, received)
        finally:
            for run in runs:
                run.stop()
        base, current = (_read_result(run) for run in runs)
    return base, current


@contextmanager
def _noting_stop_signals() -> Iterator[list[int]]:
    """Collect stop signals instead of dying of them.

    An exception raised by a handler could land between starting a side and recording it, or
    inside the cleanup, and leave processes or files behind; ``_wait_for_all`` acts on them.
    """
    received: list[int] = []
    previous = {
        number: signal.signal(number, lambda signum, _frame: received.append(signum))
        for number in STOP_SIGNALS
        if signal.getsignal(number) is not signal.SIG_IGN
    }
    try:
        yield received
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _extract(commit: str, tree: Path, *, archive: Path) -> None:
    """Write the commit's whole tree, so REPO_ROOT holds every file its code may read."""
    _git("archive", "--format=tar", f"--output={archive}", commit)
    with tarfile.open(archive) as files:
        files.extractall(tree, filter="data")


_ML_TASKS_ALIAS = '''\
"""Expose shiro_mlops.ml_tasks as the pre-rename shiro_mlops.tasks package."""
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys

_NEW = "shiro_mlops.ml_tasks"
_OLD = "shiro_mlops.tasks"


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, real_name: str) -> None:
        self.real_name = real_name

    def create_module(self, spec):
        return importlib.import_module(self.real_name)

    def exec_module(self, module) -> None:
        return None


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname != _NEW and not fullname.startswith(_NEW + "."):
            return None
        real_name = _OLD + fullname[len(_NEW) :]
        real_spec = importlib.util.find_spec(real_name)
        if real_spec is None:
            return None
        spec = importlib.machinery.ModuleSpec(
            fullname,
            _AliasLoader(real_name),
            origin=real_spec.origin,
            is_package=real_spec.submodule_search_locations is not None,
        )
        if spec.submodule_search_locations is not None:
            spec.submodule_search_locations = real_spec.submodule_search_locations
        return spec


sys.meta_path.insert(0, _AliasFinder())
'''


def _alias_renamed_ml_tasks(tree: Path, work_dir: Path, side: str) -> Path | None:
    """Let this tree's scenarios import ml_tasks against a base that still has tasks."""
    package = tree / "src" / "shiro_mlops"
    if (package / "ml_tasks").exists() or not (package / "tasks").is_dir():
        return None
    alias_dir = work_dir / f"{side}-ml-tasks-alias"
    alias_dir.mkdir()
    (alias_dir / "sitecustomize.py").write_text(_ML_TASKS_ALIAS, encoding="utf-8")
    return alias_dir


def _wait_for_all(runs: Sequence[ScenarioRun], received: Sequence[int]) -> None:
    """Return when every side succeeded; raise as soon as one fails or a stop signal came."""
    while True:
        if received:
            raise ExecutionFailedError(f"stopped by {signal.Signals(received[0]).name}")
        exit_codes = {run.name: run.poll() for run in runs}
        if failed := [
            f"{name} side failed (exit {code})" for name, code in exit_codes.items() if code
        ]:
            raise ExecutionFailedError(f"the {' and the '.join(failed)}; its output is above")
        if None not in exit_codes.values():
            return
        time.sleep(POLL_SECONDS)


def _read_result(run: ScenarioRun) -> SideResult:
    result = SideResult.read(run.name, run.out)
    result.require_own_tree(run.tree)
    return result


def _markdown(
    base_commit: str,
    current_tree: str,
    base: SideResult,
    current: SideResult,
    comparison: Comparison,
) -> str:
    step = base.origin_step_hours
    found = len(comparison.differences)
    lines = [
        f"### Gate reports: {f'{found} differences' if found else 'identical'}",
        "",
        f"- Mode: one origin every {'hour' if step == 1 else f'{step} hours'}",
        f"- Base: `{base_commit}`",
        f"- Current: working tree on {current_tree}",
        f"- Scenarios: {comparison.scenarios}, values compared: {comparison.values}, "
        f"differences: {found}",
        "",
        "| Scenario | Base verdict | Current verdict | Differences |",
        "| --- | --- | --- | --- |",
        *_verdict_rows(base, current, comparison),
    ]
    if found:
        lines += [
            "",
            "| Scenario | Field | Base | Current |",
            "| --- | --- | --- | --- |",
            *(
                f"| {_code(difference.scenario)} | {_code(field_path(difference.path))} "
                f"| {_value(difference.before)} | {_value(difference.after)} |"
                for difference in comparison.differences
            ),
        ]
    return "\n".join(lines)


def _verdict_rows(base: SideResult, current: SideResult, comparison: Comparison) -> list[str]:
    return [
        f"| {_code(scenario)} | {_value(report.get('verdict', MISSING))} "
        f"| {_value(current.reports[scenario].get('verdict', MISSING))} "
        f"| {sum(difference.scenario == scenario for difference in comparison.differences)} |"
        for scenario, report in base.reports.items()
    ]


def _value(value: object) -> str:
    return "(no such field)" if value is MISSING else _code(json.dumps(value, ensure_ascii=False))


def _code(text: str) -> str:
    """A Markdown code span that stays inside its table cell."""
    escaped = text.replace("|", "\\|")
    return f"`` {escaped} ``" if "`" in escaped else f"`{escaped}`"


if __name__ == "__main__":
    raise SystemExit(main())
