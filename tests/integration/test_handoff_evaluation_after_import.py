"""Hand-off evaluation where this stack imports: no verdict on unverified data (#594).

Scoring is a stand-in that fails every package, so a verdict other than ``failed`` shows the
package was not gated.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dagster import DagsterInstance, Definitions, RunConfig
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.pipelines import handoff_evaluation as pipeline
from shiro_mlops.pipelines.handoff_evaluation import HandoffEvaluationConfig
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.tasks.handoff_evaluation import DueEvaluation, EvaluationReason
from tests.helpers import (
    ScoringStandIn,
    handoff_provenance,
    record_activation,
    record_submission,
    record_verdict,
    store_golden_artifact,
    write_desired_state,
)
from tests.raw_import_objects import FORECAST_089, REGIONS, UNITS, one_object_of_every_source
from tests.run_start_imports import NOT_VERIFIED, ImportingStack, enable_importing, states

TASK = DYNAMIC_HORIZON_FORECAST
EARLIER = datetime(2026, 12, 2, 9, 0)


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deployed_tasks()
    (tmp_path / "repo" / "serving").mkdir(parents=True)
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    for task_id in deployed_tasks():
        write_desired_state(settings.serving_dir, task_id)


@pytest.fixture
def importing(monkeypatch: pytest.MonkeyPatch) -> ImportingStack:
    stack = enable_importing(monkeypatch)
    stack.objects.add(*one_object_of_every_source())
    return stack


@pytest.fixture
def scored(monkeypatch: pytest.MonkeyPatch) -> ScoringStandIn:
    """Whatever the evaluator would score with ``evaluate_gate`` fails its candidate instead."""
    stand_in = ScoringStandIn(Verdict.FAILED)
    monkeypatch.setattr(pipeline, "evaluate_gate", stand_in)
    build = pipeline.platform_handoff_evaluator
    monkeypatch.setattr(
        pipeline,
        "platform_handoff_evaluator",
        lambda engine, **parts: build(engine, **{"evaluate": stand_in, **parts}),
    )
    return stand_in


def _submit(engine: Engine, *, on_dev: bool = True) -> str:
    sha256 = store_golden_artifact(
        settings.handoffs_dir, TASK, provenance=handoff_provenance(), max_horizon_hours=168
    )
    record_submission(engine, TASK, sha256, on_dev=on_dev, at=EARLIER)
    return sha256


def _verdict(engine: Engine, sha256: str, verdict: Verdict, opponent: str | None = None) -> None:
    record_verdict(
        engine, TASK, sha256, opponent, verdict, provenance=Provenance.HANDOFF, at=EARLIER
    )


def _run(repository: TimeSeriesRepository, sha256: str, reason: EvaluationReason) -> dict[str, Any]:
    """Run the evaluation and return the op's metadata; the run must succeed."""
    job = Definitions(
        jobs=[pipeline.handoff_evaluation_job], resources={"time_series_repo": repository}
    ).resolve_job_def(pipeline.HANDOFF_EVALUATION_JOB)
    config = HandoffEvaluationConfig(task_id=TASK, model_sha256=sha256, reason=reason.value)
    result = job.execute_in_process(
        run_config=RunConfig(ops={"evaluate_handoff": config}),
        instance=DagsterInstance.ephemeral(),
    )
    assert result.success
    [output] = [event for event in result.all_node_events if event.is_successful_output]
    return {key: value.value for key, value in output.step_output_data.metadata.items()}


def _newest(engine: Engine, sha256: str) -> GateVerdict:
    return GateVerdictStore(engine).for_candidate(TASK, sha256)[-1].verdict


def _due(repository: TimeSeriesRepository, day: datetime) -> list[DueEvaluation]:
    evaluator = pipeline.platform_handoff_evaluator(repository.engine)
    return evaluator.due(deployed_tasks(), today=day.date())


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_a_submission_is_checked_but_judged_inconclusive_and_is_due_again_the_next_day(
    test_repo: TimeSeriesRepository, importing: ImportingStack, scored: ScoringStandIn, how: str
) -> None:
    sha256 = _submit(test_repo.engine)
    importing.fail(test_repo.engine, REGIONS, how)

    metadata = _run(test_repo, sha256, EvaluationReason.SUBMITTED)

    assert scored.opponents == []
    verdict = _newest(test_repo.engine, sha256)
    assert (verdict.verdict, verdict.opponent_sha256) == (Verdict.INCONCLUSIVE, None)
    assert "raw-response import did not verify" in verdict.report["reason"]
    assert f"{REGIONS}: {how} (" in verdict.report["reason"]
    [check] = ServabilityReportStore(test_repo.engine).for_model(TASK, sha256)
    assert check.check.servable
    assert states(metadata)[REGIONS] == how
    assert importing.waiting.waits == ([10, 20, 40] if how == "unreachable" else [])

    today = verdict.evaluated_at
    assert _due(test_repo, today) == []
    [again] = _due(test_repo, today + timedelta(days=1))
    assert (again.model_sha256, again.reason) == (sha256, EvaluationReason.INCONCLUSIVE)


@pytest.mark.parametrize("reason", [EvaluationReason.INCONCLUSIVE, EvaluationReason.STALE_PIN])
def test_the_other_reasons_are_judged_inconclusive_too(
    test_repo: TimeSeriesRepository,
    importing: ImportingStack,
    scored: ScoringStandIn,
    reason: EvaluationReason,
) -> None:
    """A stale pass was reached against the naive baseline; a platform model serves since."""
    engine = test_repo.engine
    sha256 = _submit(engine)
    stale = reason is EvaluationReason.STALE_PIN
    _verdict(engine, sha256, Verdict.PASSED if stale else Verdict.INCONCLUSIVE)
    serving = store_golden_artifact(settings.models_dir, TASK)
    won = record_verdict(engine, TASK, serving, at=EARLIER)
    record_activation(engine, TASK, serving, basis_record_id=won.id, at=EARLIER)
    importing.fail(engine, FORECAST_089, "unreachable")

    _run(test_repo, sha256, reason)

    assert scored.opponents == []
    verdict = _newest(engine, sha256)
    assert (verdict.verdict, verdict.opponent_sha256) == (Verdict.INCONCLUSIVE, serving)


def test_a_final_verdict_stands_whatever_the_import(
    test_repo: TimeSeriesRepository, importing: ImportingStack, scored: ScoringStandIn
) -> None:
    sha256 = _submit(test_repo.engine)
    _verdict(test_repo.engine, sha256, Verdict.FAILED)
    importing.fail(test_repo.engine, REGIONS, "unreachable")

    _run(test_repo, sha256, EvaluationReason.STALE_PIN)

    assert len(GateVerdictStore(test_repo.engine).for_candidate(TASK, sha256)) == 1


def test_a_source_only_the_package_declares_is_waited_for_and_reported_like_the_tasks_own(
    test_repo: TimeSeriesRepository,
    importing: ImportingStack,
    scored: ScoringStandIn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every deployed task's own model reads what its packages do, so the task's side is narrowed."""
    monkeypatch.setattr(pipeline, "sources_of_task", lambda task: (REGIONS,))
    sha256 = _submit(test_repo.engine)
    importing.fail(test_repo.engine, FORECAST_089, "unreachable")

    metadata = _run(test_repo, sha256, EvaluationReason.SUBMITTED)

    assert importing.waiting.waits == [10, 20, 40]
    assert metadata["raw_import_result"].startswith(f"{FORECAST_089}: unreachable (")
    assert _newest(test_repo.engine, sha256).verdict is Verdict.INCONCLUSIVE


def test_a_package_whose_declaration_cannot_be_read_is_left_to_the_servability_check(
    test_repo: TimeSeriesRepository, importing: ImportingStack, scored: ScoringStandIn
) -> None:
    sha256 = _submit(test_repo.engine)
    (settings.handoffs_dir / TASK / sha256 / "declaration.json").write_text("{", encoding="utf-8")

    metadata = _run(test_repo, sha256, EvaluationReason.SUBMITTED)

    [check] = ServabilityReportStore(test_repo.engine).for_model(TASK, sha256)
    assert not check.check.servable
    assert metadata["raw_import_result"] == "verified"


def test_a_package_that_is_not_servable_gets_no_verdict(
    test_repo: TimeSeriesRepository, importing: ImportingStack, scored: ScoringStandIn
) -> None:
    sha256 = _submit(test_repo.engine, on_dev=False)
    importing.fail(test_repo.engine, REGIONS, "unreachable")

    _run(test_repo, sha256, EvaluationReason.SUBMITTED)

    [check] = ServabilityReportStore(test_repo.engine).for_model(TASK, sha256)
    assert not check.check.servable
    assert GateVerdictStore(test_repo.engine).for_candidate(TASK, sha256) == ()


@pytest.mark.parametrize("failing", [None, UNITS])
def test_a_package_is_gated_when_every_source_its_models_read_is_verified(
    test_repo: TimeSeriesRepository,
    importing: ImportingStack,
    scored: ScoringStandIn,
    failing: str | None,
) -> None:
    sha256 = _submit(test_repo.engine)
    if failing is not None:
        importing.fail(test_repo.engine, failing, "unreachable")

    before = taiwan_now().date()
    metadata = _run(test_repo, sha256, EvaluationReason.SUBMITTED)

    assert importing.calls[-1]["full_comparison_day"] in {before, taiwan_now().date()}
    assert scored.opponents == [None]
    assert _newest(test_repo.engine, sha256).verdict is Verdict.FAILED
    assert metadata["raw_import_result"] == "verified"
