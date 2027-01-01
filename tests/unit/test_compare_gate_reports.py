"""Unit tests for the report comparison in scripts/compare_gate_reports.py.

Reports are what json.loads gives for each side's file: one mapping per scenario name.
"""

from __future__ import annotations

import json
import math

import pytest
from compare_gate_reports import (
    MISSING,
    Difference,
    ExecutionFailedError,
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
