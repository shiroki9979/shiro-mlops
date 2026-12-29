"""Judging candidate models through ``CandidateEvaluator`` (docs/reference/ml-tasks.md §8.5).

A candidate is checked and the check recorded, and only a servable one is gated. The
evaluator is opened as the platform opens it; the scoring (``evaluate_gate``) is a
stand-in that reaches the verdict each example names, so no model is trained. What the
gate judges is covered by ``tests/unit/test_gate_judgement.py`` and
``tests/integration/test_evaluation_gate.py``. Expected values come from #557,
#558 and ADR-0020 §2.3.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityCheck, ServabilityReportStore
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.tasks import candidate_evaluation
from shiro_mlops.tasks.candidate_evaluation import (
    CandidateEvaluator,
    ReplacedModel,
    open_candidate_evaluator,
)
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import model_directory_sha256
from shiro_mlops.tasks.model_versions import ModelNotServableError
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityRule
from tests.helpers import (
    ScoringStandIn,
    golden_model,
    model_versions_in,
    record_activation,
    record_verdict,
    store_golden_artifact,
    task_runtime,
    write_desired_state,
)

TASK = deployed_task(DYNAMIC_HORIZON_FORECAST)
AS_OF = datetime(2026, 12, 1, 9, 0)
JUDGED_AT = datetime(2026, 12, 1, 9, 5)
EARLIER = AS_OF - timedelta(days=3)
# 固定成品的訓練截止之外的另一個時刻，讓重訓的結果有不同的雜湊。
RETRAINED = datetime(2026, 9, 20, 2, 0)


@pytest.fixture
def scoring() -> ScoringStandIn:
    return ScoringStandIn(Verdict.PASSED)


@pytest.fixture
def evaluator(sqlite_engine: Engine, tmp_path: Path, scoring: ScoringStandIn) -> CandidateEvaluator:
    return open_candidate_evaluator(
        sqlite_engine,
        model_versions_in(sqlite_engine, tmp_path),
        clock=lambda: JUDGED_AT,
        evaluate=scoring,
    )


@pytest.fixture
def runtime(test_repo: TimeSeriesRepository) -> TaskRuntime:
    return task_runtime(test_repo)


@pytest.fixture
def package(tmp_path: Path) -> str:
    """A stored, servable hand-off package from a study."""
    return _store_package(tmp_path)


def _store_package(tmp_path: Path, **declared: object) -> str:
    provenance = {
        "origin": "handoff",
        "freeze_sha256": "f" * 64,
        "frozen_at": "2026-09-21T00:00:00",
        "source_revision": "a" * 40,
        "study_directory": "lab/2026-09-21-recipe-study",
    }
    return store_golden_artifact(
        tmp_path / "handoffs", TASK.task_id, provenance=provenance, **declared
    )


def _serve(engine: Engine, tmp_path: Path, **declared: object) -> str:
    """Store a platform model and make it the serving model."""
    sha256 = store_golden_artifact(tmp_path / "models", TASK.task_id, **declared)
    record_activation(engine, TASK.task_id, sha256, at=EARLIER)
    return sha256


def _checks(engine: Engine, sha256: str) -> list[ServabilityCheck]:
    recorded = ServabilityReportStore(engine).for_model(TASK.task_id, sha256)
    return [check.check for check in recorded]


def _verdicts(engine: Engine, sha256: str) -> list[GateVerdict]:
    recorded = GateVerdictStore(engine).for_candidate(TASK.task_id, sha256)
    return [verdict.verdict for verdict in recorded]


def test_a_servable_package_without_a_verdict_is_checked_then_gated_against_the_serving_model(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    package: str,
) -> None:
    serving = _serve(sqlite_engine, tmp_path)

    evaluated = evaluator.evaluate_handoff(
        TASK, package, runtime, source_revision_on_dev=True, as_of=AS_OF
    )

    assert evaluated.servability.servable
    assert evaluated.gate is not None and evaluated.gate.evaluated
    (check,) = _checks(sqlite_engine, package)
    assert (check.servable, check.stage, check.provenance) == (
        True,
        "inference",
        Provenance.HANDOFF,
    )
    (verdict,) = _verdicts(sqlite_engine, package)
    assert evaluated.gate.recorded.verdict == verdict
    assert (verdict.verdict, verdict.opponent_sha256) == (Verdict.PASSED, serving)
    assert verdict.candidate_provenance is Provenance.HANDOFF
    assert (verdict.window_end, verdict.evaluated_at) == (AS_OF, JUDGED_AT)
    assert scoring.opponents == [serving]


def test_a_package_that_is_not_servable_leaves_only_its_check(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    package: str,
) -> None:
    """The ancestry rule is judged from what the caller read in the hand-off record."""
    evaluated = evaluator.evaluate_handoff(
        TASK, package, runtime, source_revision_on_dev=False, as_of=AS_OF
    )

    assert evaluated.servability.rules == (ServabilityRule.SOURCE_REVISION_NOT_ON_DEV,)
    assert evaluated.gate is None
    (check,) = _checks(sqlite_engine, package)
    assert not check.servable
    assert [violation["rule"] for violation in check.violations] == [
        "servability-source-revision-not-on-dev"
    ]
    assert _verdicts(sqlite_engine, package) == []
    assert scoring.opponents == []


@pytest.mark.parametrize("verdict", list(Verdict))
def test_a_package_that_has_a_verdict_is_only_checked_again(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    package: str,
    verdict: Verdict,
) -> None:
    """The same bytes submitted again keep any verdict they have, ``inconclusive`` included."""
    kept = record_verdict(
        sqlite_engine,
        TASK.task_id,
        package,
        None,
        verdict,
        provenance=Provenance.HANDOFF,
        at=EARLIER,
    )

    evaluated = evaluator.evaluate_handoff(
        TASK, package, runtime, source_revision_on_dev=True, as_of=AS_OF
    )

    assert evaluated.servability.servable
    assert evaluated.gate is None
    assert len(_checks(sqlite_engine, package)) == 1
    assert _verdicts(sqlite_engine, package) == [kept.verdict]
    assert scoring.opponents == []


def test_before_any_model_serves_a_package_is_gated_against_the_naive_baseline(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    package: str,
) -> None:
    """A stored platform model that never served is no opponent of a hand-off."""
    standing_by = store_golden_artifact(tmp_path / "models", TASK.task_id)
    record_verdict(sqlite_engine, TASK.task_id, standing_by, at=EARLIER)

    evaluator.evaluate_handoff(TASK, package, runtime, source_revision_on_dev=True, as_of=AS_OF)

    assert scoring.opponents == [None]
    (verdict,) = _verdicts(sqlite_engine, package)
    assert verdict.opponent_sha256 is None


def test_the_recorded_check_names_the_commit_the_host_runs(
    evaluator: CandidateEvaluator, runtime: TaskRuntime, sqlite_engine: Engine, package: str
) -> None:
    WorktreeUpdateStore(sqlite_engine).append(
        WorktreeUpdate(
            from_commit="b" * 40,
            to_commit="c" * 40,
            target_commit="c" * 40,
            method=UpdateMethod.FULL,
            outcome=UpdateOutcome.SUCCEEDED,
            forced=False,
            detail="",
            updated_at=EARLIER,
        )
    )

    evaluator.evaluate_handoff(TASK, package, runtime, source_revision_on_dev=False, as_of=AS_OF)

    (check,) = _checks(sqlite_engine, package)
    assert check.platform_commit == "c" * 40


def test_a_serving_model_that_does_not_load_leaves_the_check_and_no_verdict(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    package: str,
) -> None:
    serving = _serve(sqlite_engine, tmp_path, max_horizon_hours=24)

    with pytest.raises(ModelNotServableError, match=serving):
        evaluator.evaluate_handoff(TASK, package, runtime, source_revision_on_dev=True, as_of=AS_OF)

    (check,) = _checks(sqlite_engine, package)
    assert check.servable
    assert _verdicts(sqlite_engine, package) == []
    assert scoring.opponents == []


def test_a_reevaluation_gates_against_the_serving_model_and_records_no_check(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    package: str,
) -> None:
    """Pending against the naive baseline; a model serves now, so it is judged against that one."""
    record_verdict(
        sqlite_engine,
        TASK.task_id,
        package,
        None,
        Verdict.INCONCLUSIVE,
        provenance=Provenance.HANDOFF,
        at=EARLIER,
    )
    serving = _serve(sqlite_engine, tmp_path)

    outcome = evaluator.reevaluate_handoff(TASK, package, runtime, as_of=AS_OF)

    assert outcome.evaluated
    newest = _verdicts(sqlite_engine, package)[-1]
    assert outcome.recorded.verdict == newest
    assert (newest.verdict, newest.opponent_sha256) == (Verdict.PASSED, serving)
    assert (newest.window_end, newest.evaluated_at) == (AS_OF, JUDGED_AT)
    assert scoring.opponents == [serving]
    assert _checks(sqlite_engine, package) == []


def test_a_reevaluation_keeps_a_failed_verdict_without_scoring(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    package: str,
) -> None:
    failed = record_verdict(
        sqlite_engine,
        TASK.task_id,
        package,
        None,
        Verdict.FAILED,
        provenance=Provenance.HANDOFF,
        at=EARLIER,
    )

    outcome = evaluator.reevaluate_handoff(TASK, package, runtime, as_of=AS_OF)

    assert (outcome.recorded, outcome.evaluated) == (failed, False)
    assert _verdicts(sqlite_engine, package) == [failed.verdict]
    assert scoring.opponents == []


def test_a_package_that_does_not_load_is_not_judged_again(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
) -> None:
    """Servable when checked, but no longer: a platform change may have made it so."""
    package = _store_package(tmp_path, max_horizon_hours=24)

    with pytest.raises(ModelNotServableError, match=package):
        evaluator.reevaluate_handoff(TASK, package, runtime, as_of=AS_OF)

    assert _verdicts(sqlite_engine, package) == []
    assert _checks(sqlite_engine, package) == []
    assert scoring.opponents == []


@pytest.fixture
def staging(tmp_path: Path) -> Path:
    """The empty directory a training run hands over for its result."""
    directory = tmp_path / "staging"
    directory.mkdir()
    return directory


def _stored(tmp_path: Path) -> set[str]:
    """The platform models in the store, by directory name."""
    return {path.name for path in (tmp_path / "models" / TASK.task_id).glob("[!.]*")}


def test_before_any_platform_model_a_winning_result_is_gated_against_the_naive_baseline_and_stored(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(), staging, runtime, as_of=AS_OF
    )

    assert evaluated.sha256 == model_directory_sha256(staging)
    assert evaluated.servability.servable
    (check,) = _checks(sqlite_engine, evaluated.sha256)
    assert (check.servable, check.stage, check.provenance) == (
        True,
        "inference",
        Provenance.PLATFORM,
    )
    assert evaluated.gate is not None
    (verdict,) = _verdicts(sqlite_engine, evaluated.sha256)
    assert evaluated.gate.recorded.verdict == verdict
    assert (verdict.verdict, verdict.opponent_sha256) == (Verdict.PASSED, None)
    assert verdict.candidate_provenance is Provenance.PLATFORM
    assert (verdict.window_end, verdict.evaluated_at) == (AS_OF, JUDGED_AT)
    assert scoring.opponents == [None]
    assert evaluated.installed == tmp_path / "models" / TASK.task_id / evaluated.sha256
    assert model_directory_sha256(evaluated.installed) == evaluated.sha256
    assert evaluated.replaced is None


def test_a_training_result_that_is_not_servable_leaves_only_its_check(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(max_horizon_hours=24), staging, runtime, as_of=AS_OF
    )

    assert evaluated.servability.rules == (ServabilityRule.HORIZON_TOO_SHORT,)
    assert evaluated.gate is None
    assert (evaluated.installed, evaluated.replaced) == (None, None)
    (check,) = _checks(sqlite_engine, evaluated.sha256)
    assert not check.servable
    assert check.provenance is Provenance.PLATFORM
    assert [v["rule"] for v in check.violations] == ["servability-horizon-too-short"]
    assert _verdicts(sqlite_engine, evaluated.sha256) == []
    assert scoring.opponents == []
    assert _stored(tmp_path) == set()


def _platform_model(engine: Engine, tmp_path: Path, **declared: object) -> str:
    """Store a platform model that won against the naive baseline and never served."""
    sha256 = store_golden_artifact(tmp_path / "models", TASK.task_id, **declared)
    record_verdict(engine, TASK.task_id, sha256, at=EARLIER)
    return sha256


@pytest.mark.parametrize("verdict", [Verdict.FAILED, Verdict.INCONCLUSIVE])
def test_a_result_that_does_not_win_is_judged_against_the_platform_model_and_not_stored(
    sqlite_engine: Engine, runtime: TaskRuntime, tmp_path: Path, staging: Path, verdict: Verdict
) -> None:
    """The opponent is the platform model, not the hand-off that serves."""
    platform = _platform_model(sqlite_engine, tmp_path)
    serving = _store_package(tmp_path)
    record_activation(
        sqlite_engine,
        TASK.task_id,
        serving,
        provenance=Provenance.HANDOFF,
        basis_record_id=1,
        at=EARLIER,
    )
    scoring = ScoringStandIn(verdict)
    evaluator = open_candidate_evaluator(
        sqlite_engine, model_versions_in(sqlite_engine, tmp_path), evaluate=scoring
    )

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    (recorded,) = _verdicts(sqlite_engine, evaluated.sha256)
    assert (recorded.verdict, recorded.opponent_sha256) == (verdict, platform)
    assert evaluated.gate is not None and evaluated.gate.recorded.verdict == recorded
    assert (evaluated.installed, evaluated.replaced) == (None, None)
    assert _stored(tmp_path) == {platform}


def test_a_winner_replaces_a_platform_model_that_never_served_and_removes_it(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    write_desired_state(tmp_path / "serving", TASK.task_id)
    platform = _platform_model(sqlite_engine, tmp_path)

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    assert evaluated.replaced == ReplacedModel(platform, removed=True)
    assert _stored(tmp_path) == {evaluated.sha256}
    versions = model_versions_in(sqlite_engine, tmp_path).snapshot(TASK.task_id)
    assert versions.platform_sha256 == evaluated.sha256


def test_a_winner_leaves_a_replaced_platform_model_that_served(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    """It served before the hand-off that serves now, so it can still be rolled back to."""
    write_desired_state(tmp_path / "serving", TASK.task_id)
    platform = _serve(sqlite_engine, tmp_path)
    record_activation(
        sqlite_engine,
        TASK.task_id,
        _store_package(tmp_path),
        provenance=Provenance.HANDOFF,
        basis_record_id=1,
        at=EARLIER,
    )

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    assert evaluated.replaced == ReplacedModel(platform, removed=False)
    assert _stored(tmp_path) == {platform, evaluated.sha256}


def test_a_winner_leaves_a_replaced_platform_model_that_is_pinned(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    platform = _platform_model(sqlite_engine, tmp_path)
    write_desired_state(tmp_path / "serving", TASK.task_id, pinned=platform)

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    assert evaluated.replaced == ReplacedModel(platform, removed=False)
    assert _stored(tmp_path) == {platform, evaluated.sha256}


@pytest.fixture
def invalid_desired_state(tmp_path: Path) -> None:
    """``serving/<task_id>.toml`` as a hand edit may leave it: ``auto_train`` is not a boolean."""
    serving = tmp_path / "serving"
    serving.mkdir()
    (serving / f"{TASK.task_id}.toml").write_text("auto_train = 'yes'\n", encoding="utf-8")


@pytest.mark.usefixtures("invalid_desired_state")
def test_an_invalid_desired_state_does_not_stop_a_result_that_loses(
    sqlite_engine: Engine, runtime: TaskRuntime, tmp_path: Path, staging: Path
) -> None:
    """A manual run trains whatever the desired state says; only removal needs the file."""
    platform = _platform_model(sqlite_engine, tmp_path)
    scoring = ScoringStandIn(Verdict.FAILED)
    evaluator = open_candidate_evaluator(
        sqlite_engine, model_versions_in(sqlite_engine, tmp_path), evaluate=scoring
    )

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    assert evaluated.gate is not None
    assert evaluated.gate.recorded.verdict.verdict is Verdict.FAILED
    assert (evaluated.installed, evaluated.replaced) == (None, None)
    assert _stored(tmp_path) == {platform}


@pytest.mark.usefixtures("invalid_desired_state")
def test_an_invalid_desired_state_leaves_the_replaced_model_to_the_daily_cleanup(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    """The winner stays stored; the reason names the file, for the run to log."""
    platform = _platform_model(sqlite_engine, tmp_path)

    evaluated = evaluator.evaluate_training_result(
        TASK, golden_model(training_cutoff=RETRAINED), staging, runtime, as_of=AS_OF
    )

    assert scoring.opponents == [platform]
    assert evaluated.installed is not None
    assert evaluated.replaced is not None
    assert (evaluated.replaced.sha256, evaluated.replaced.removed) == (platform, False)
    assert evaluated.replaced.kept_because is not None
    assert f"serving/{TASK.task_id}.toml" in evaluated.replaced.kept_because
    assert _stored(tmp_path) == {platform, evaluated.sha256}


def test_a_platform_model_that_does_not_load_leaves_the_check_and_no_verdict(
    evaluator: CandidateEvaluator,
    runtime: TaskRuntime,
    scoring: ScoringStandIn,
    sqlite_engine: Engine,
    tmp_path: Path,
    staging: Path,
) -> None:
    platform = _platform_model(sqlite_engine, tmp_path, max_horizon_hours=24)

    with pytest.raises(ModelNotServableError, match=platform):
        evaluator.evaluate_training_result(TASK, golden_model(), staging, runtime, as_of=AS_OF)

    result = model_directory_sha256(staging)
    (check,) = _checks(sqlite_engine, result)
    assert check.servable
    assert _verdicts(sqlite_engine, result) == []
    assert scoring.opponents == []
    assert _stored(tmp_path) == {platform}


def test_the_module_knows_neither_dagster_nor_mlflow_nor_the_settings() -> None:
    """Direct imports only: ``shiro_mlops.tasks.input_catalog`` reads the settings for itself."""
    tree = ast.parse(Path(candidate_evaluation.__file__).read_text(encoding="utf-8"))
    imported = {
        name
        for node in ast.walk(tree)
        for name in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    }

    assert "shiro_mlops.tasks.gate" in imported
    assert not {
        name
        for name in imported
        if name.split(".")[0] in {"dagster", "mlflow"}
        or name.startswith(("shiro_mlops.core.config", "shiro_mlops.pipelines"))
    }
