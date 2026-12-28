"""Platform training past the gate: when the desired-state file is read, and what an invalid one does.

Only a winner that replaces a platform model needs ``serving/<task_id>.toml`` (to keep a
pinned replaced model). The gate itself is replaced by a stub returning a fixed verdict;
what it judges is covered by ``tests/unit/test_gate_judgement.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import ActivationStore, Provenance
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
    Verdict,
)
from shiro_mlops.pipelines import task_pipelines
from shiro_mlops.pipelines.task_pipelines import GatedResult, gate_platform_result
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.gate import Contender, GateOutcome
from shiro_mlops.tasks.model_store import (
    LoadedModel,
    ModelStore,
    model_directory,
    model_directory_sha256,
)
from shiro_mlops.tasks.model_versions import ModelVersions, TaskModelVersions

TASK = deployed_task(DYNAMIC_HORIZON_FORECAST)
AS_OF = datetime(2026, 12, 1, 0, 0)


class _FileModel:
    """A stand-in for a declared model: saving writes one file that names it."""

    def __init__(self, name: str) -> None:
        self.name = name

    def save(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "model.txt").write_text(self.name, encoding="utf-8")


def _contender(tmp_path: Path, name: str) -> Contender:
    staging = tmp_path / f"staging-{name}"
    model = _FileModel(name)
    model.save(staging)
    return Contender(model_directory_sha256(staging), model)  # type: ignore[arg-type]


def _verdict(candidate: str, opponent: str | None, verdict: Verdict) -> GateVerdict:
    return GateVerdict(
        task_id=TASK.task_id,
        candidate_sha256=candidate,
        candidate_provenance=Provenance.PLATFORM,
        opponent_sha256=opponent,
        verdict=verdict,
        scorer_version=1,
        core_metric="mape",
        tolerance=0.05,
        candidate_core_metric=5.0,
        opponent_core_metric=None if opponent is None else 5.1,
        naive_core_metric=8.0,
        window_start=AS_OF - timedelta(days=14),
        window_end=AS_OF,
        report={},
        evaluated_at=AS_OF,
    )


@pytest.fixture
def invalid_serving_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    serving = tmp_path / "repo" / "serving"
    serving.mkdir(parents=True)
    path = serving / f"{TASK.task_id}.toml"
    path.write_text("auto_train = 'yes'\n", encoding="utf-8")
    monkeypatch.setattr(settings, "REPO_ROOT", serving.parent)
    return path


@pytest.fixture
def stub_gate(monkeypatch: pytest.MonkeyPatch) -> list[Verdict]:
    """Make the gate record and return the next queued verdict for whatever it is given."""
    queued: list[Verdict] = []

    def gate(match: Any, runtime: Any, verdicts: GateVerdictStore) -> GateOutcome:
        opponent = None if match.opponent is None else match.opponent.sha256
        recorded: RecordedGateVerdict = verdicts.append(
            _verdict(match.candidate.sha256, opponent, queued.pop(0))
        )
        return GateOutcome(recorded, evaluated=True)

    monkeypatch.setattr(task_pipelines, "gate_candidate", gate)
    monkeypatch.setattr(ModelVersions, "load_platform", _load_stand_in)
    return queued


def _load_stand_in(
    models: ModelVersions, task: TaskDefinition, versions: TaskModelVersions
) -> LoadedModel | None:
    """The stand-in models hold no artifact, so none is checked or read."""
    sha256 = versions.platform_sha256
    return None if sha256 is None else LoadedModel(_FileModel("loaded"), sha256)  # type: ignore[arg-type]


def _gate(engine: Engine, candidate: Contender) -> GatedResult:
    return gate_platform_result(engine, TASK, candidate, None, as_of=AS_OF)  # type: ignore[arg-type]


def test_an_invalid_desired_state_file_does_not_stop_a_result_reaching_the_gate(
    sqlite_engine: Engine,
    isolated_models_dir: Path,
    invalid_serving_file: Path,
    stub_gate: list[Verdict],
    tmp_path: Path,
) -> None:
    """A manual run trains whatever the desired state says; only removal needs the file."""
    stub_gate.append(Verdict.FAILED)

    gated = _gate(sqlite_engine, _contender(tmp_path, "loser"))

    assert gated.verdict.verdict is Verdict.FAILED
    assert gated.installed is None
    assert gated.replaced is None


def test_an_invalid_desired_state_file_leaves_the_replaced_model_to_the_daily_cleanup(
    sqlite_engine: Engine,
    isolated_models_dir: Path,
    invalid_serving_file: Path,
    stub_gate: list[Verdict],
    tmp_path: Path,
) -> None:
    """The winner stays stored and the run succeeds; the warning names the file and why."""
    stub_gate.extend([Verdict.PASSED, Verdict.PASSED])
    first = _contender(tmp_path, "first")
    _gate(sqlite_engine, first)

    gated = _gate(sqlite_engine, _contender(tmp_path, "winner"))

    assert gated.verdict.verdict is Verdict.PASSED
    assert gated.installed is not None and gated.installed.is_dir()
    assert gated.replaced is not None
    assert gated.replaced.sha256 == first.sha256
    assert not gated.replaced.removed
    assert gated.replaced.kept_because is not None
    assert f"serving/{invalid_serving_file.name}" in gated.replaced.kept_because
    assert model_directory(settings.models_dir, TASK.task_id, first.sha256).is_dir()


def test_a_readable_desired_state_file_removes_the_replaced_model_that_never_served(
    sqlite_engine: Engine,
    isolated_models_dir: Path,
    invalid_serving_file: Path,
    stub_gate: list[Verdict],
    tmp_path: Path,
) -> None:
    invalid_serving_file.write_text("auto_train = true\n", encoding="utf-8")
    stub_gate.extend([Verdict.PASSED, Verdict.PASSED])
    first = _contender(tmp_path, "first")
    _gate(sqlite_engine, first)

    gated = _gate(sqlite_engine, _contender(tmp_path, "winner"))

    assert gated.replaced is not None
    assert gated.replaced.removed
    assert gated.replaced.kept_because is None
    assert not model_directory(settings.models_dir, TASK.task_id, first.sha256).exists()
    assert ModelStore(settings.models_dir, ActivationStore(sqlite_engine)).stored_sha256s(
        TASK.task_id
    ) == (gated.installed.name,)  # type: ignore[union-attr]
