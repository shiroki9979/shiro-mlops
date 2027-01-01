"""The scenario set, the sampling and the CLI of ``python -m tests.scenarios.gate_reports``.

Only cheap scenarios are evaluated here; ``make compare-reports`` runs them all.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import fields
from pathlib import Path

import pytest

import shiro_mlops
from shiro_mlops.core.config import settings
from shiro_mlops.data.gate_verdict_store import GateVerdict
from shiro_mlops.ml_tasks import gate
from tests.scenarios.gate_reports import (
    SCENARIOS,
    SamplingNotAppliedError,
    main,
    scenario_report,
)

NO_LOAD_KNOWN_IN_TIME = "起點當下都沒有負載 / 異常旗標 / naive / platform"
EMPTY_DATABASE = "資料庫沒有負載 / 異常旗標 / naive / platform"
SCENARIO_NAMED = {scenario.name: scenario for scenario in SCENARIOS}


def test_the_scenarios_are_every_regime_task_type_and_opponent_under_unique_names() -> None:
    assert len(SCENARIO_NAMED) == len(SCENARIOS) == 54
    assert sorted(Counter(scenario.regime for scenario in SCENARIOS).values()) == [6] * 9
    assert sorted(Counter(scenario.task for scenario in SCENARIOS).values()) == [18] * 3
    assert Counter(scenario.against_model for scenario in SCENARIOS) == {True: 27, False: 27}


@pytest.mark.parametrize(
    ("mode", "step", "origins"), [([], 5, 67), (["--every-hour"], 1, 335)], ids=["sampled", "all"]
)
def test_the_requested_scenarios_are_written_with_every_verdict_field(
    tmp_path: Path, mode: list[str], step: int, origins: int
) -> None:
    out = tmp_path / "reports.json"
    only = ["--only", EMPTY_DATABASE, "--only", NO_LOAD_KNOWN_IN_TIME]

    main(["--out", str(out), "--jobs", "2", *only, *mode])

    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["source"] == shiro_mlops.__file__
    assert written["tasks_dir"] == str(settings.tasks_dir.resolve())
    assert written["origin_step_hours"] == step
    assert set(written["reports"]) == {EMPTY_DATABASE, NO_LOAD_KNOWN_IN_TIME}
    row = written["reports"][NO_LOAD_KNOWN_IN_TIME]
    assert set(row) == {field.name for field in fields(GateVerdict)}
    assert (row["verdict"], row["window_start"]) == ("inconclusive", "2026-11-17 00:15:00")
    assert row["report"]["origins"] == origins
    assert len(row["report"]["candidate"]["rejected_origins"]) == origins
    assert written["reports"][EMPTY_DATABASE]["report"]["origins"] == 0


@pytest.mark.parametrize("name", [EMPTY_DATABASE, NO_LOAD_KNOWN_IN_TIME])
def test_a_gate_that_never_asks_evaluation_window_for_its_origins_is_an_error(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    whole_window, evaluate = gate.evaluation_window, gate.evaluate_gate

    def evaluate_whole_window(match, runtime):
        with monkeypatch.context() as patch:
            patch.setattr(gate, "evaluation_window", whole_window)
            return evaluate(match, runtime)

    monkeypatch.setattr(gate, "evaluate_gate", evaluate_whole_window)

    with pytest.raises(SamplingNotAppliedError, match="never called"):
        scenario_report(SCENARIO_NAMED[name], origin_step_hours=5)


def test_a_gate_that_evaluates_other_origins_than_the_sampled_ones_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole_window, evaluate = gate.evaluation_window, gate.evaluate_gate

    def evaluate_after_ignoring_the_sample(match, runtime):
        cutoff = match.candidate.model.declaration.training_cutoff
        gate.evaluation_window([cutoff], as_of=match.as_of, last_actual_hour=match.as_of)
        with monkeypatch.context() as patch:
            patch.setattr(gate, "evaluation_window", whole_window)
            return evaluate(match, runtime)

    monkeypatch.setattr(gate, "evaluate_gate", evaluate_after_ignoring_the_sample)

    with pytest.raises(SamplingNotAppliedError, match="335 origins"):
        scenario_report(SCENARIO_NAMED[NO_LOAD_KNOWN_IN_TIME], origin_step_hours=5)


def test_an_unknown_scenario_is_an_error_listing_the_valid_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["--out", str(tmp_path / "reports.json"), "--only", "沒有這個情境"])

    assert exited.value.code != 0
    error = capsys.readouterr().err
    assert all(name in error for name in SCENARIO_NAMED)


def test_a_failed_scenario_is_named_and_leaves_no_earlier_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "reports.json"
    out.write_text("{}", encoding="utf-8")

    def refuse(match, runtime):
        raise LookupError("no such task")

    monkeypatch.setattr(gate, "evaluate_gate", refuse)

    with pytest.raises(RuntimeError, match=EMPTY_DATABASE):
        main(["--out", str(out), "--only", EMPTY_DATABASE])

    assert not out.exists()
