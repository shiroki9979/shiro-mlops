"""Unit tests for the report comparison in scripts/compare_gate_reports.py.

Reports are what json.loads gives for each side's file: one mapping per scenario name.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest
from compare_gate_reports import (
    MISSING,
    Difference,
    ExecutionFailedError,
    ScenarioRun,
    compare_reports,
    field_path,
)

SCENARIO = "即時 / 負載曲線 / 模型"


def report(**fields: object) -> dict[str, object]:
    return {SCENARIO: {"verdict": "passed", **fields}}


def test_identical_reports_have_no_differences_and_every_value_is_counted() -> None:
    fields = {"tolerance": 0.02, "report": {"origins": [1, 2], "opponent": None, "metrics": {}}}

    comparison = compare_reports(report(**fields), report(**json.loads(json.dumps(fields))))

    assert comparison.differences == ()
    assert comparison.scenarios == 1
    assert comparison.values == 6


def test_a_float_differing_in_its_last_bit_is_a_difference() -> None:
    comparison = compare_reports(
        report(report={"naive": {"core_metric": 0.1 + 0.2}}),
        report(report={"naive": {"core_metric": 0.3}}),
    )

    assert comparison.differences == (
        Difference(SCENARIO, ("report", "naive", "core_metric"), 0.1 + 0.2, 0.3),
    )
    assert comparison.values == 2


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (0.0, -0.0),
        (1, 1.0),
        (True, 1),
        (False, 0.0),
        (1.0, math.nextafter(1.0, 2.0)),
        (math.nan, None),
        (math.nan, "NaN"),
        ("1", 1),
        ([], {}),
        ([], None),
    ],
)
def test_values_that_only_look_alike_are_differences(before: object, after: object) -> None:
    assert len(compare_reports(report(x=before), report(x=after)).differences) == 1
    assert len(compare_reports(report(x=after), report(x=before)).differences) == 1


def test_nan_equals_nan() -> None:
    assert compare_reports(report(x=math.nan), report(x=float("nan"))).differences == ()


def test_a_field_on_one_side_only_is_a_difference_even_when_it_is_null() -> None:
    added = compare_reports(report(), report(opponent_sha256=None))
    removed = compare_reports(report(opponent_sha256=None), report())

    assert added.differences == (Difference(SCENARIO, ("opponent_sha256",), MISSING, None),)
    assert removed.differences == (Difference(SCENARIO, ("opponent_sha256",), None, MISSING),)
    assert added.values == 2


def test_lists_of_different_length_differ_at_each_extra_element() -> None:
    comparison = compare_reports(report(origins=["a", "b", "c"]), report(origins=["a"]))

    assert comparison.differences == (
        Difference(SCENARIO, ("origins", 1), "b", MISSING),
        Difference(SCENARIO, ("origins", 2), "c", MISSING),
    )


def test_a_key_holding_a_dot_is_not_mistaken_for_a_nested_field() -> None:
    comparison = compare_reports(report(x={"a.b": 1}), report(x={"a": {"b": 1}}))

    assert [field_path(difference.path) for difference in comparison.differences] == [
        'x["a.b"]',
        "x.a.b",
    ]


def test_field_paths_show_list_positions() -> None:
    assert field_path(("report", "segments", 3, "wape")) == "report.segments[3].wape"


@pytest.mark.parametrize("swapped", [False, True])
def test_a_scenario_on_one_side_only_is_an_execution_failure(swapped: bool) -> None:
    sides = [report(), report() | {"extra scenario": {"verdict": "passed"}}]
    before, after = reversed(sides) if swapped else sides

    with pytest.raises(ExecutionFailedError, match="extra scenario"):
        compare_reports(before, after)


def test_comparing_no_scenarios_is_an_execution_failure() -> None:
    with pytest.raises(ExecutionFailedError, match="no scenarios"):
        compare_reports({}, {})


# Stands in for tests/scenarios/gate_reports.py: a side starts in its work directory, so a module
# of that name there is the one it runs. It reports what the side's interpreter imported.
IMPORT_PROBE = """
import importlib, json, sys

def origin(name):
    try:
        return importlib.import_module(name).__file__
    except ModuleNotFoundError:
        return None

new = origin("shiro_mlops.ml_tasks.runner")
old = origin("shiro_mlops.tasks.runner")
found = {
    "new": new,
    "old": old,
    "same_module": sys.modules.get("shiro_mlops.ml_tasks.runner")
    is sys.modules.get("shiro_mlops.tasks.runner"),
    "sibling": sys.modules["shiro_mlops.ml_tasks.runner"].SIBLING_FILE,
    "sitecustomize": getattr(sys.modules.get("sitecustomize"), "__file__", None),
}
with open(sys.argv[sys.argv.index("--out") + 1], "w", encoding="utf-8") as out:
    json.dump(found, out)
"""


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree_with(tree: Path, *packages: str) -> Path:
    """A source tree whose shiro_mlops holds only these packages, each with a runner module."""
    _write(tree / "src/shiro_mlops/__init__.py")
    for package in packages:
        directory = tree / "src/shiro_mlops" / package
        _write(directory / "__init__.py")
        _write(directory / "sibling.py", "FILE = __file__\n")
        _write(directory / "runner.py", "from .sibling import FILE as SIBLING_FILE\n")
    return tree


def _imports_of_a_side_running(tree: Path, work_dir: Path) -> dict[str, object]:
    for package in ("tests", "tests/scenarios"):
        _write(work_dir / package / "__init__.py")
    _write(work_dir / "tests/scenarios/gate_reports.py", IMPORT_PROBE)
    run = ScenarioRun("base", tree, work_dir, [])
    try:
        deadline = time.monotonic() + 30
        while (exit_code := run.poll()) is None and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        run.stop()
    assert exit_code == 0
    found: dict[str, object] = json.loads(run.out.read_text(encoding="utf-8"))
    return found


def test_a_tree_from_before_the_rename_serves_ml_tasks_from_its_own_tasks(tmp_path: Path) -> None:
    tree = _tree_with(tmp_path / "tree", "tasks")

    found = _imports_of_a_side_running(tree, tmp_path / "work")

    tasks = tree / "src/shiro_mlops/tasks"
    assert found["new"] == str(tasks / "runner.py")
    assert found["old"] == str(tasks / "runner.py")
    assert found["sibling"] == str(tasks / "sibling.py")
    assert found["same_module"] is True


@pytest.mark.parametrize("packages", [("ml_tasks",), ("ml_tasks", "tasks")])
def test_a_tree_that_has_ml_tasks_gets_no_alias(tmp_path: Path, packages: tuple[str, ...]) -> None:
    tree = _tree_with(tmp_path / "tree", *packages)

    found = _imports_of_a_side_running(tree, tmp_path / "work")

    ml_tasks = tree / "src/shiro_mlops/ml_tasks"
    assert found["new"] == str(ml_tasks / "runner.py")
    assert found["sibling"] == str(ml_tasks / "sibling.py")
    assert found["same_module"] is False
    assert not str(found["sitecustomize"]).startswith(str(tmp_path))
