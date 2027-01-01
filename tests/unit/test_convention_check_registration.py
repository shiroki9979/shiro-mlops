"""Every registered convention check is in a CI command and in the script's ``--help``.

The CI workflow and the module docstring of ``scripts/check_conventions.py`` each repeat the
names registered in ``CHECKS``; a check missing from the workflow would silently never run.
Only the commands are read: a step that ``if:`` or ``continue-on-error:`` disables still counts.
"""

import argparse
import re
import shlex
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import check_conventions
import pytest
import yaml
from check_conventions import CHECKS

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SCRIPT = "scripts/check_conventions.py"
SHELL_OPERATOR = re.compile(r"[();<>|&]+")
# A name with no description, on its line or the next, does not count as an entry.
DOCSTRING_ENTRY = re.compile(r"^ {2}(\S+)(?: +|\n {3,})\S", re.MULTILINE)
IN_SYNC: dict[str, set[str]] = {"missing": set(), "unregistered": set()}


def _drift(names: set[str]) -> dict[str, set[str]]:
    return {"missing": set(CHECKS) - names, "unregistered": names - set(CHECKS)}


def _run_steps(document: dict) -> Iterator[dict]:
    for job in document["jobs"].values():
        yield from (step for step in job.get("steps", []) if "run" in step)


def _shell_lines(run: str) -> list[str]:
    return run.replace("\\\n", " ").splitlines()


def _simple_commands(line: str) -> list[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for word in lexer:
        if SHELL_OPERATOR.fullmatch(word):
            commands.append([])
        else:
            commands[-1].append(word)
    return commands


def _named_checks(arguments: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(prog=SCRIPT)
    parser.add_argument("checks", nargs="*")
    parser.add_argument("--base")
    parser.add_argument("--head")
    return parser.parse_args(arguments).checks


def _invocations(line: str) -> list[list[str]]:
    """The checks each run of the script on this line names; an empty list means all of them."""
    if SCRIPT not in line:
        return []
    return [
        _named_checks(words[words.index(SCRIPT) + 1 :])
        for words in _simple_commands(line)
        if ("python", SCRIPT) in pairwise(words)
    ]


def _checks_run_by(workflow: str) -> set[str]:
    invocations = [
        names
        for step in _run_steps(yaml.safe_load(workflow))
        for line in _shell_lines(step["run"])
        for names in _invocations(line)
    ]
    assert invocations, f"no `run:` command in the workflow runs `python {SCRIPT}`"
    return {name for names in invocations for name in (names or CHECKS)}


def _checks_described_in(docstring: str) -> set[str]:
    return set(DOCSTRING_ENTRY.findall(docstring.partition("\nChecks:\n")[2]))


def _workflow_without(check: str) -> str:
    document = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    for step in _run_steps(document):
        # An invocation left with no name would run every check, so its whole line goes.
        step["run"] = "\n".join(
            re.sub(rf"(?<!\S){re.escape(check)}(?!\S)", "", line)
            for line in _shell_lines(step["run"])
            if [check] not in _invocations(line)
        )
    return yaml.safe_dump(document)


def _docstring_without(check: str) -> str:
    entry = rf"^ {{2}}{re.escape(check)}(?!\S).*\n(?: {{3,}}.*\n)*"
    return re.sub(entry, "", check_conventions.__doc__, flags=re.MULTILINE)


def _workflow_running(command: str) -> str:
    step = {"name": f"python {SCRIPT} step-name", "run": command}
    return yaml.safe_dump({"jobs": {"docs": {"steps": [step]}}})


def test_ci_runs_exactly_the_registered_checks() -> None:
    drift = _drift(_checks_run_by(CI_WORKFLOW.read_text(encoding="utf-8")))

    assert drift == IN_SYNC, f"{CI_WORKFLOW.name} and CHECKS in {SCRIPT} disagree: {drift}"


def test_the_docstring_describes_exactly_the_registered_checks() -> None:
    drift = _drift(_checks_described_in(check_conventions.__doc__))

    assert drift == IN_SYNC, f"the docstring and CHECKS in {SCRIPT} disagree: {drift}"


@pytest.mark.parametrize("check", CHECKS)
def test_a_check_dropped_from_ci_is_reported_as_missing(check: str) -> None:
    current = _drift(_checks_run_by(CI_WORKFLOW.read_text(encoding="utf-8")))

    drift = _drift(_checks_run_by(_workflow_without(check)))

    assert drift == {**current, "missing": current["missing"] | {check}}


@pytest.mark.parametrize("check", CHECKS)
def test_a_check_dropped_from_the_docstring_is_reported_as_missing(check: str) -> None:
    current = _drift(_checks_described_in(check_conventions.__doc__))

    drift = _drift(_checks_described_in(_docstring_without(check)))

    assert drift == {**current, "missing": current["missing"] | {check}}


@pytest.mark.parametrize(
    ("entry", "checks"),
    [
        pytest.param("  new-check  Reads files.", {"new-check"}, id="unregistered-name"),
        pytest.param("  new-check\n             Reads files.", {"new-check"}, id="text-below"),
        pytest.param("  new-check", set(), id="no-description"),
    ],
)
def test_only_names_with_a_description_count_as_described(entry: str, checks: set[str]) -> None:
    assert _checks_described_in(f"Summary.\n\nChecks:\n{entry}\n") == checks


@pytest.mark.parametrize(
    ("command", "checks"),
    [
        pytest.param(f"python {SCRIPT} new-check", {"new-check"}, id="unregistered-name"),
        pytest.param(f'python {SCRIPT} --base "$B" --head=c a', {"a"}, id="option-values"),
        pytest.param(f"python {SCRIPT} a \\\n  b && echo c", {"a", "b"}, id="continued-line"),
        pytest.param(f"python {SCRIPT} a # b\n# python {SCRIPT} c", {"a"}, id="shell-comments"),
        pytest.param(f"python {SCRIPT} --base main", set(CHECKS), id="no-name-runs-all"),
    ],
)
def test_only_names_passed_to_the_script_count_as_run(command: str, checks: set[str]) -> None:
    assert _checks_run_by(_workflow_running(command)) == checks


def test_a_workflow_that_never_runs_the_script_fails_clearly() -> None:
    with pytest.raises(AssertionError, match="no `run:` command"):
        _checks_run_by(_workflow_running(f"uv run python -m mypy {SCRIPT}"))
