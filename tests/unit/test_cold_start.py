"""Cold-start stage of an ML task, from its platform records, model store and minimum accumulation.

Each test writes gate verdicts, activations and stored models, then reads the stage, its
reason and the issuing decision. The stages, their order and their reasons are those of
docs/reference/dagster-schedules.md §1.
"""

import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import Verdict
from shiro_mlops.ml_tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.ml_tasks.definition import require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.pipelines.cold_start import (
    ColdStart,
    ColdStartStage,
    ScheduleDecision,
    read_cold_start,
    read_issuing_decision,
)
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.task_types import get_task_type
from tests.helpers import (
    ModelHost,
    install_model_double,
    record_activation,
    record_verdict,
    store_named_model,
    unactivated_model_double,
)

TASK = DYNAMIC_HORIZON_FORECAST
TRAINING_JOB = TaskPipelineNames(TASK).training_job
T0 = datetime(2026, 9, 27, 0, 0)
LOSER = "1" * 64
GUIDE = "docs/how-to/recover-training-after-load-cold-start.md"

ACCUMULATED = TrainingLoadReadiness(
    valid_hours=24, required_hours=24, legacy_rows=0, latest_hour=T0
)
SHORT = TrainingLoadReadiness(valid_hours=23, required_hours=24, legacy_rows=0, latest_hour=T0)
LEGACY = TrainingLoadReadiness(valid_hours=24, required_hours=24, legacy_rows=1, latest_hour=T0)
each_unmet_accumulation = pytest.mark.parametrize("readiness", [SHORT, LEGACY])


def _cold_start(host: ModelHost, readiness: TrainingLoadReadiness = ACCUMULATED) -> ColdStart:
    return read_cold_start(TASK, readiness=readiness, models=host.versions)


def _issuing(host: ModelHost) -> ScheduleDecision:
    return read_issuing_decision(TASK, models=host.versions)


def _lost_the_gate(
    host: ModelHost,
    verdict: Verdict = Verdict.INCONCLUSIVE,
    reason: str = "no origin to score",
    *,
    hours: int = 0,
) -> None:
    record_verdict(
        host.engine,
        TASK,
        LOSER,
        verdict=verdict,
        report={"reason": reason},
        at=T0 + timedelta(hours=hours),
    )


def _hand_off(host: ModelHost, *, stored: bool = True) -> str:
    """A hand-off package that passed the gate and serves; returns its SHA-256."""
    sha256 = store_named_model(settings.handoffs_dir, TASK, "handoff")
    passed = record_verdict(host.engine, TASK, sha256, provenance=Provenance.HANDOFF, at=T0)
    record_activation(
        host.engine,
        TASK,
        sha256,
        provenance=Provenance.HANDOFF,
        basis_record_id=passed.id,
        at=T0,
    )
    if not stored:
        shutil.rmtree(settings.handoffs_dir / TASK / sha256)
    return sha256


def test_a_stored_serving_model_is_serving_and_issues(model_host: ModelHost) -> None:
    saved = install_model_double(model_host)

    cold_start = _cold_start(model_host)

    assert cold_start.stage is ColdStartStage.SERVING
    assert saved.sha256 in cold_start.reason
    assert _issuing(model_host).runs


def test_a_serving_hand_off_is_serving_though_the_platform_never_trained(
    model_host: ModelHost,
) -> None:
    sha256 = _hand_off(model_host)

    cold_start = _cold_start(model_host)

    assert cold_start.stage is ColdStartStage.SERVING
    assert sha256 in cold_start.reason
    assert _issuing(model_host).runs


@each_unmet_accumulation
def test_a_serving_task_stays_serving_when_the_accumulation_falls_short_again(
    model_host: ModelHost, readiness: TrainingLoadReadiness
) -> None:
    """For example after ``min_training_hours`` is raised, or legacy rows are written back."""
    install_model_double(model_host)

    assert _cold_start(model_host, readiness).stage is ColdStartStage.SERVING


def test_a_later_lost_gate_does_not_take_a_serving_task_back(model_host: ModelHost) -> None:
    install_model_double(model_host)
    _lost_the_gate(model_host)

    assert _cold_start(model_host).stage is ColdStartStage.SERVING


@each_unmet_accumulation
def test_a_serving_model_missing_from_the_store_comes_before_every_waiting_stage(
    model_host: ModelHost, readiness: TrainingLoadReadiness
) -> None:
    saved = install_model_double(model_host)
    shutil.rmtree(saved.directory)
    record_verdict(model_host.engine, TASK, "2" * 64, at=T0)

    assert _cold_start(model_host, readiness).stage is ColdStartStage.SERVING_MODEL_NOT_STORED


def test_a_missing_platform_model_is_named_with_both_remedies_and_the_rollback_count(
    model_host: ModelHost,
) -> None:
    for name in ("first", "second"):
        record_activation(
            model_host.engine, TASK, store_named_model(settings.models_dir, TASK, name), at=T0
        )
    saved = install_model_double(model_host)
    shutil.rmtree(saved.directory)

    cold_start = _cold_start(model_host)

    assert cold_start.stage is ColdStartStage.SERVING_MODEL_NOT_STORED
    assert cold_start.reason == (
        f"The serving model {saved.sha256} is not stored: "
        f"{settings.models_dir / TASK / saved.sha256} does not exist. Restore the directory "
        f"of the same SHA-256 there, or pin a model that served before in serving/{TASK}.toml "
        f"(2 still stored); see {GUIDE} section 7."
    )
    assert _issuing(model_host).skip_reason == cold_start.reason


def test_a_missing_hand_off_is_looked_for_among_the_hand_off_packages(
    model_host: ModelHost,
) -> None:
    sha256 = _hand_off(model_host, stored=False)

    reason = _cold_start(model_host).reason

    assert str(settings.handoffs_dir / TASK / sha256) in reason
    assert "(0 still stored)" in reason


@pytest.mark.parametrize("readiness", [ACCUMULATED, SHORT, LEGACY])
def test_a_gate_winner_no_activation_names_awaits_activation(
    model_host: ModelHost, readiness: TrainingLoadReadiness
) -> None:
    winner = unactivated_model_double(model_host).sha256
    record_verdict(model_host.engine, TASK, winner, at=T0)
    _lost_the_gate(model_host, hours=1)

    cold_start = _cold_start(model_host, readiness)

    assert cold_start.stage is ColdStartStage.AWAITING_ACTIVATION
    assert winner in cold_start.reason
    assert f"'{TASK} desired state'" in cold_start.reason
    assert _issuing(model_host).skip_reason == cold_start.reason


@pytest.mark.parametrize(
    ("readiness", "stage"),
    [(SHORT, ColdStartStage.ACCUMULATING), (LEGACY, ColdStartStage.BLOCKED_BY_LEGACY_ROWS)],
)
def test_an_unmet_accumulation_comes_before_a_lost_gate_but_issuing_names_the_lost_gate(
    model_host: ModelHost, readiness: TrainingLoadReadiness, stage: ColdStartStage
) -> None:
    """Issuing never reads the load table, so it answers with what the records alone say."""
    assert _cold_start(model_host, readiness).stage is stage

    _lost_the_gate(model_host)

    cold_start = _cold_start(model_host, readiness)
    assert cold_start.stage is stage
    assert cold_start.reason == readiness.reason
    assert _issuing(model_host).skip_reason == _cold_start(model_host, ACCUMULATED).reason


@pytest.mark.parametrize("verdict", [Verdict.FAILED, Verdict.INCONCLUSIVE])
def test_a_first_training_that_lost_the_gate_awaits_a_winner_and_says_why(
    model_host: ModelHost, verdict: Verdict
) -> None:
    _lost_the_gate(model_host, Verdict.FAILED, "an earlier reason", hours=0)
    _lost_the_gate(model_host, verdict, "too few pair days", hours=1)

    cold_start = _cold_start(model_host)

    assert cold_start.stage is ColdStartStage.AWAITING_GATE_WINNER
    assert f"{verdict.value} at 2026-09-27T01:00:00: too few pair days" in cold_start.reason
    assert "an earlier reason" not in cold_start.reason
    assert f"the next {TRAINING_JOB} run produces another candidate" in cold_start.reason
    assert _issuing(model_host).skip_reason == cold_start.reason


def test_a_task_without_any_record_awaits_its_first_training(model_host: ModelHost) -> None:
    cold_start = _cold_start(model_host)

    assert cold_start.stage is ColdStartStage.AWAITING_FIRST_TRAINING
    assert ACCUMULATED.reason in cold_start.reason
    assert TRAINING_JOB in cold_start.reason
    assert _issuing(model_host).skip_reason == (
        f"No platform training result of {TASK} has a gate verdict yet, and no model serves."
    )


@pytest.mark.parametrize("verdict", [Verdict.FAILED, Verdict.INCONCLUSIVE, Verdict.PASSED])
def test_a_verdict_on_a_hand_off_does_not_count_as_platform_training(
    model_host: ModelHost, verdict: Verdict
) -> None:
    record_verdict(
        model_host.engine, TASK, LOSER, verdict=verdict, provenance=Provenance.HANDOFF, at=T0
    )

    assert _cold_start(model_host).stage is ColdStartStage.AWAITING_FIRST_TRAINING
    assert "No platform training result" in (_issuing(model_host).skip_reason or "")


def test_stored_files_no_record_names_are_no_model(model_host: ModelHost) -> None:
    unactivated_model_double(model_host)

    assert _cold_start(model_host).stage is ColdStartStage.AWAITING_FIRST_TRAINING


def test_the_stage_is_read_without_loading_the_model(
    model_host: ModelHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_model_double(model_host)
    task_type = get_task_type(require_training(deployed_task(TASK)).task_type)

    def refuse_to_load(directory: Path) -> None:
        raise AssertionError(f"loaded {directory}")

    monkeypatch.setattr(task_type, "load", refuse_to_load)

    assert _cold_start(model_host).stage is ColdStartStage.SERVING
