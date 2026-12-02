"""The servability check: whether the platform can serve an artifact, judged in three stages.

Each rule code has a case that triggers it, made by breaking one thing in a copy of the
golden artifact; trial inference rules use a task type whose model misbehaves.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from itertools import count
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from shiro_mlops.tasks.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import model_directory_sha256
from shiro_mlops.tasks.servability import ServabilityRule, ServabilityStage, check_servability
from shiro_mlops.tasks.types.base import PredictionData, TaskModel
from shiro_mlops.tasks.types.recursive_regression import RecursiveRegression

GOLDEN_V1 = (
    Path(__file__).parents[1] / "fixtures" / "artifacts" / "recursive_regression" / "format_v1"
)

Edit = Callable[[dict[str, Any]], None]
Distortion = Callable[[pd.DataFrame], pd.DataFrame]


def _task() -> TaskDefinition:
    return deployed_task(DYNAMIC_HORIZON_FORECAST)


@pytest.fixture
def artifact(tmp_path: Path) -> Path:
    """A copy of the golden artifact to break one rule at a time."""
    directory = tmp_path / "artifact"
    shutil.copytree(GOLDEN_V1, directory)
    return directory


def _edit_declaration(directory: Path, edit: Edit) -> None:
    path = directory / DECLARATION_FILE
    declaration = json.loads(path.read_text(encoding="utf-8"))
    edit(declaration)
    path.write_text(json.dumps(declaration), encoding="utf-8")


def _set(*location: str | int, value: object) -> Edit:
    def edit(declaration: dict[str, Any]) -> None:
        target: Any = declaration
        for part in location[:-1]:
            target = target[part]
        target[location[-1]] = value

    return edit


def _handoff(*, frozen_at: str) -> Edit:
    return _set(
        "provenance",
        value={
            "origin": "handoff",
            "freeze_sha256": "f" * 64,
            "frozen_at": frozen_at,
            "source_revision": "a" * 40,
            "study_directory": "lab/2026-09-21-recipe-study",
        },
    )


def _declaring(edit: Edit) -> Callable[[Path], None]:
    return lambda directory: _edit_declaration(directory, edit)


def test_the_golden_artifact_is_servable(artifact: Path) -> None:
    report = check_servability(artifact, _task())

    assert report.violations == ()
    assert report.servable
    assert report.stage is ServabilityStage.INFERENCE


# --- static rules -------------------------------------------------------------------------

STATIC_CASES: dict[ServabilityRule, Callable[[Path], object]] = {
    ServabilityRule.FILE_NOT_ALLOWED: lambda d: (d / "notes.md").write_text("hi"),
    ServabilityRule.DECLARATION_SCHEMA: _declaring(_set("format_version", value=2)),
    ServabilityRule.TASK_MISMATCH: _declaring(_set("task_id", value="another_task")),
    ServabilityRule.TASK_TYPE_UNREGISTERED: _declaring(_set("task_type", value="transformer")),
    ServabilityRule.OUTPUT_CONTRACT_MISMATCH: _declaring(
        _set("output_contract", value="anomaly_flag")
    ),
    ServabilityRule.FEATURE_KIND_UNSUPPORTED: _declaring(
        _set("features", 0, "kind", value="fourier_terms")
    ),
    ServabilityRule.INPUT_NOT_IN_CATALOG: _declaring(
        _set("inputs", "weather", "fields", value=["temperature", "wind_speed"])
    ),
    ServabilityRule.TASK_TYPE_PARAMS_SCHEMA: _declaring(
        _set("task_type_params", value={"threshold": 0.5})
    ),
    ServabilityRule.HORIZON_TOO_SHORT: _declaring(_set("max_horizon_hours", value=24)),
    ServabilityRule.TRAINING_CUTOFF_AFTER_FREEZE: _declaring(
        _handoff(frozen_at="2026-09-20T12:00:00")
    ),
}


@pytest.mark.parametrize("rule", list(STATIC_CASES), ids=str)
def test_each_static_rule_is_reported_by_its_code(artifact: Path, rule: ServabilityRule) -> None:
    STATIC_CASES[rule](artifact)

    report = check_servability(artifact, _task())

    assert report.rules == (rule,)
    assert report.stage is ServabilityStage.STATIC
    assert not report.servable


def test_a_subdirectory_and_a_symbolic_link_are_not_allowed(artifact: Path) -> None:
    (artifact / "nested").mkdir()
    (artifact / "linked.txt").symlink_to(artifact / "model.txt")

    report = check_servability(artifact, _task())

    assert [(v.rule, v.path) for v in report.violations] == [
        (ServabilityRule.FILE_NOT_ALLOWED, "linked.txt"),
        (ServabilityRule.FILE_NOT_ALLOWED, "nested"),
    ]


def test_a_declaration_that_is_a_symbolic_link_is_never_read(
    artifact: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.json"
    (artifact / DECLARATION_FILE).rename(outside)
    (artifact / DECLARATION_FILE).symlink_to(outside)

    report = check_servability(artifact, _task())

    assert [(v.rule, v.path) for v in report.violations] == [
        (ServabilityRule.DECLARATION_SCHEMA, ""),
        (ServabilityRule.FILE_NOT_ALLOWED, DECLARATION_FILE),
    ]


def test_every_static_violation_is_listed_at_once_with_its_declaration_path(
    artifact: Path,
) -> None:
    (artifact / "extra.bin").write_bytes(b"\0")
    _edit_declaration(artifact, _set("task_id", value="another_task"))
    _edit_declaration(artifact, _set("features", 1, "kind", value="fourier_terms"))
    _edit_declaration(
        artifact,
        _set("inputs", "weather", "reference_points", value=[{"alias": "Atlantis", "weight": 1}]),
    )
    _edit_declaration(artifact, _set("max_horizon_hours", value=24))

    report = check_servability(artifact, _task())

    assert sorted((v.rule, v.path) for v in report.violations) == sorted(
        [
            (ServabilityRule.FILE_NOT_ALLOWED, "extra.bin"),
            (ServabilityRule.TASK_MISMATCH, "task_id"),
            (ServabilityRule.FEATURE_KIND_UNSUPPORTED, "features[1].kind"),
            (ServabilityRule.INPUT_NOT_IN_CATALOG, "inputs.weather.reference_points[0].alias"),
            (ServabilityRule.HORIZON_TOO_SHORT, "max_horizon_hours"),
        ]
    )


def test_schema_violations_are_each_listed_with_their_path(artifact: Path) -> None:
    _edit_declaration(artifact, _set("format_version", value=2))
    _edit_declaration(artifact, _set("max_horizon_hours", value=0))

    report = check_servability(artifact, _task())

    assert [(v.rule, v.path) for v in report.violations] == [
        (ServabilityRule.DECLARATION_SCHEMA, "format_version"),
        (ServabilityRule.DECLARATION_SCHEMA, "max_horizon_hours"),
    ]


def test_a_source_revision_off_the_development_branch_is_judged_only_when_asked(
    artifact: Path,
) -> None:
    _edit_declaration(artifact, _handoff(frozen_at="2026-09-21T01:00:00"))

    pre_check = check_servability(artifact, _task())
    platform = check_servability(artifact, _task(), source_revision_on_dev=lambda commit: False)

    assert pre_check.servable
    assert platform.rules == (ServabilityRule.SOURCE_REVISION_NOT_ON_DEV,)
    assert platform.violations[0].path == "provenance.source_revision"


# --- the directory hash -------------------------------------------------------------------


def test_a_matching_directory_hash_is_servable(artifact: Path) -> None:
    report = check_servability(artifact, _task(), expected_sha256=model_directory_sha256(artifact))

    assert report.servable


def test_a_hash_mismatch_parses_no_file(artifact: Path) -> None:
    expected = model_directory_sha256(artifact)
    (artifact / DECLARATION_FILE).write_text("{not json", encoding="utf-8")
    (artifact / "model.txt").write_text("tampered", encoding="utf-8")

    report = check_servability(artifact, _task(), expected_sha256=expected)

    assert report.rules == (ServabilityRule.SHA256_MISMATCH,)
    assert report.stage is ServabilityStage.STATIC


# --- size ---------------------------------------------------------------------------------


def test_an_npz_over_the_limit_unpacked_is_rejected_before_loading(artifact: Path) -> None:
    np.savez_compressed(artifact / "model.npz", weights=np.zeros(1_000_000))
    limit = 1_000_000
    assert sum(path.stat().st_size for path in artifact.iterdir()) < limit
    loaded: list[Path] = []

    class WithArrays(RecursiveRegression):
        artifact_files = frozenset({"model.txt", "model.npz"})

        def load(self, directory: Path, declaration: Declaration) -> Any:
            loaded.append(directory)
            return super().load(directory, declaration)

    report = check_servability(
        artifact,
        _task(),
        task_types={RecursiveRegression.name: WithArrays()},
        max_total_bytes=limit,
    )

    assert report.rules == (ServabilityRule.SIZE_EXCEEDED,)
    assert report.stage is ServabilityStage.STATIC
    assert loaded == []


# --- loading and trial inference ----------------------------------------------------------


def test_files_the_task_type_cannot_load_fail_the_load_stage(artifact: Path) -> None:
    (artifact / "model.txt").write_text("not a booster", encoding="utf-8")

    report = check_servability(artifact, _task())

    assert report.rules == (ServabilityRule.LOAD_FAILED,)
    assert report.stage is ServabilityStage.LOAD


class _Misbehaving:
    """A loaded model whose predictions are distorted."""

    def __init__(self, model: TaskModel, distort: Distortion) -> None:
        self._model = model
        self._distort = distort

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return self._distort(self._model.predict(data))

    def save(self, directory: Path) -> None:
        self._model.save(directory)


def _distorting(distort: Distortion) -> RecursiveRegression:
    class Distorted(RecursiveRegression):
        def load(self, directory: Path, declaration: Declaration) -> Any:
            return _Misbehaving(super().load(directory, declaration), distort)

    return Distorted()


def _raise(predictions: pd.DataFrame) -> pd.DataFrame:
    raise RuntimeError("model blew up")


def _drifting() -> Distortion:
    calls = count()
    return lambda p: p.assign(predicted_load_mw=p["predicted_load_mw"] + next(calls))


INFERENCE_CASES: dict[ServabilityRule, Callable[[], Distortion]] = {
    ServabilityRule.INFERENCE_FAILED: lambda: _raise,
    ServabilityRule.OUTPUT_SHAPE: lambda: lambda p: p.head(24),
    ServabilityRule.OUTPUT_FIELD_NOT_IN_CONTRACT: lambda: lambda p: p.assign(lower_bound=0.0),
    ServabilityRule.NONDETERMINISTIC: _drifting,
}


@pytest.mark.parametrize("rule", list(INFERENCE_CASES), ids=str)
def test_each_trial_inference_rule_is_reported_by_its_code(
    artifact: Path, rule: ServabilityRule
) -> None:
    task_type = _distorting(INFERENCE_CASES[rule]())

    report = check_servability(artifact, _task(), task_types={task_type.name: task_type})

    assert report.rules == (rule,)
    assert report.stage is ServabilityStage.INFERENCE


def test_missing_values_and_wrong_types_break_the_output_shape(artifact: Path) -> None:
    task_type = _distorting(lambda p: p.assign(predicted_load_mw=[None, *["high"] * (len(p) - 1)]))

    report = check_servability(artifact, _task(), task_types={task_type.name: task_type})

    assert [v.message for v in report.violations] == [
        "missing values in ['predicted_load_mw']",
        "wrong types in ['predicted_load_mw']",
    ]


# --- the report ---------------------------------------------------------------------------


def test_the_report_reads_as_json_and_as_text(artifact: Path) -> None:
    _edit_declaration(artifact, _set("max_horizon_hours", value=24))

    report = check_servability(artifact, _task())

    assert json.loads(report.to_json()) == {
        "servable": False,
        "stage": "static",
        "violations": [
            {
                "rule": "servability-horizon-too-short",
                "path": "max_horizon_hours",
                "message": "supports 24 hours; output contract 'load_curve' promises 168",
            }
        ],
    }
    assert report.to_text().splitlines() == [
        "not servable (last stage run: static)",
        "- servability-horizon-too-short at max_horizon_hours: supports 24 hours; "
        "output contract 'load_curve' promises 168",
    ]


def test_every_rule_code_has_a_case_that_triggers_it() -> None:
    covered = {
        *STATIC_CASES,
        *INFERENCE_CASES,
        ServabilityRule.SHA256_MISMATCH,
        ServabilityRule.SIZE_EXCEEDED,
        ServabilityRule.SOURCE_REVISION_NOT_ON_DEV,
        ServabilityRule.LOAD_FAILED,
    }

    assert covered == set(ServabilityRule)
