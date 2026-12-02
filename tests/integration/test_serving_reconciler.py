"""The reconciler sensor (spec seam 3): desired state + platform records -> activations.

Given the desired-state files, the stored artifacts and the platform records, one tick
of the deployed ``serving_reconciler`` sensor either writes one activation or none and
says why (ADR-0020 §2.4, §5 2026-11-30 notes). Expected values come from the ticket's
acceptance criteria and the spec's examples. Artifacts are copies of the golden
artifact, made distinct by their declared training cutoff.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dagster import DagsterInstance, build_sensor_context
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.serving_reconciler import RECONCILER_SENSOR, platform_reconciler
from shiro_mlops.pipelines.smoke_check import CheckStatus, Deployment, check_desired_states
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.tasks.model_store import model_directory, model_directory_sha256
from shiro_mlops.tasks.platform_model import platform_model_sha256
from shiro_mlops.tasks.reconciler import ReconcileOutcome, ReconcileRejection
from shiro_mlops.tasks.serving_state import ServingState
from tests.helpers import fixture_clock

GOLDEN = Path(__file__).parents[1] / "fixtures" / "artifacts" / "recursive_regression" / "format_v1"
TASK = DYNAMIC_HORIZON_FORECAST
COMMIT = "c0ffee" + "0" * 34
T0 = datetime(2026, 11, 1, 0, 0)


@pytest.fixture
def repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo root whose ``serving/`` the test writes; the shipped task configs stay loaded."""
    deployed_tasks()
    root = tmp_path / "repo"
    (root / "serving").mkdir(parents=True)
    monkeypatch.setattr(settings, "REPO_ROOT", root)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    for task_id in deployed_tasks():
        _desire(task_id, pinned=None)
    return root


def _desire(task_id: str, *, pinned: str | None, auto_train: bool = True) -> None:
    lines = [f'pinned_model = "{pinned}"'] if pinned else []
    lines.append(f"auto_train = {str(auto_train).lower()}")
    (settings.serving_dir / f"{task_id}.toml").write_text("\n".join(lines) + "\n", "utf-8")


def _store(root: Path, cutoff_hour: int, **provenance: Any) -> str:
    """Store a servable copy of the golden artifact under ``root``; return its SHA-256."""
    staging = root / ".staging"
    shutil.copytree(GOLDEN, staging)
    path = staging / DECLARATION_FILE
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration["training_cutoff"] = f"2026-09-20T{cutoff_hour:02d}:00:00"
    if provenance:
        declaration["provenance"] = provenance
    path.write_text(json.dumps(declaration), encoding="utf-8")
    sha256 = model_directory_sha256(staging)
    target = model_directory(root, TASK, sha256)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(target)
    return sha256


def _platform_model(cutoff_hour: int) -> str:
    return _store(settings.models_dir, cutoff_hour)


def _handoff(cutoff_hour: int) -> str:
    return _store(
        settings.handoffs_dir,
        cutoff_hour,
        origin="handoff",
        freeze_sha256="f" * 64,
        frozen_at="2026-09-21T00:00:00",
        source_revision="a" * 40,
        study_directory="lab/2026-09-21-recipe-study",
    )


def _verdict(
    engine: Engine,
    candidate: str,
    opponent: str | None,
    verdict: Verdict,
    *,
    provenance: Provenance,
    hours: int,
    scorer_version: int = 1,
) -> int:
    return (
        GateVerdictStore(engine)
        .append(
            GateVerdict(
                task_id=TASK,
                candidate_sha256=candidate,
                candidate_provenance=provenance,
                opponent_sha256=opponent,
                verdict=verdict,
                scorer_version=scorer_version,
                core_metric="mape",
                tolerance=0.05 if provenance is Provenance.PLATFORM else None,
                candidate_core_metric=5.0,
                opponent_core_metric=None if opponent is None else 5.1,
                naive_core_metric=8.0,
                window_start=T0,
                window_end=T0 + timedelta(days=14),
                report={"reason": "fixture"},
                evaluated_at=T0 + timedelta(hours=hours),
            )
        )
        .id
    )


def _platform_win(engine: Engine, candidate: str, opponent: str | None, *, hours: int) -> int:
    return _verdict(
        engine, candidate, opponent, Verdict.PASSED, provenance=Provenance.PLATFORM, hours=hours
    )


def _handoff_verdict(
    engine: Engine, candidate: str, opponent: str | None, verdict: Verdict, *, hours: int
) -> int:
    return _verdict(
        engine, candidate, opponent, verdict, provenance=Provenance.HANDOFF, hours=hours
    )


def _activate(engine: Engine, sha256: str, verdict_id: int, *, hours: int) -> RecordedActivation:
    """An activation written earlier, as a past reconciliation would have."""
    return ActivationStore(engine).append(
        Activation(
            task_id=TASK,
            model_sha256=sha256,
            provenance=Provenance.PLATFORM,
            basis=ActivationBasis.GATE,
            basis_record_id=verdict_id,
            platform_commit=None,
            activated_at=T0 + timedelta(hours=hours),
        )
    )


def _serving_platform_model(engine: Engine, cutoff_hour: int = 1) -> str:
    """A platform model that won its cold start and serves."""
    sha256 = _platform_model(cutoff_hour)
    _activate(engine, sha256, _platform_win(engine, sha256, None, hours=1), hours=2)
    return sha256


def _host_ran(engine: Engine, commit: str) -> None:
    WorktreeUpdateStore(engine).append(
        WorktreeUpdate(
            from_commit="0" * 40,
            to_commit=commit,
            target_commit=commit,
            method=UpdateMethod.SERVING_ONLY,
            outcome=UpdateOutcome.SUCCEEDED,
            forced=False,
            detail="",
            updated_at=fixture_clock(),
        )
    )


def _tick(repository: TimeSeriesRepository) -> str:
    """Evaluate one reconciler tick as the daemon would; return its skip message."""
    with DagsterInstance.ephemeral() as instance:
        context = build_sensor_context(
            instance=instance, resources={"time_series_repo": repository}
        )
        result = defs.resolve_sensor_def(RECONCILER_SENSOR).evaluate_tick(context)
    assert not result.run_requests
    return result.skip_message or ""


def _history(engine: Engine) -> tuple[RecordedActivation, ...]:
    return ActivationStore(engine).history(TASK)


def _desired_state_check(repository: TimeSeriesRepository):
    deployment = Deployment(defs, repository, DagsterInstance.ephemeral(), fixture_clock())
    (result,) = check_desired_states(deployment, {TASK: deployed_task(TASK)})
    return result


pytestmark = pytest.mark.usefixtures("repo_root")


def test_a_platform_result_that_won_the_gate_is_activated_with_the_hosts_commit(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    winner = _platform_model(1)
    verdict_id = _platform_win(engine, winner, None, hours=1)
    _host_ran(engine, COMMIT)

    message = _tick(test_repo)
    again = _tick(test_repo)

    (activation,) = _history(engine)
    assert activation.model_sha256 == winner
    assert (
        activation.activation.provenance,
        activation.activation.basis,
        activation.activation.basis_record_id,
        activation.activation.platform_commit,
    ) == (Provenance.PLATFORM, ActivationBasis.GATE, verdict_id, COMMIT)
    assert "activated" in message and "in effect" in again
    assert _desired_state_check(test_repo).status is CheckStatus.PASS


def test_without_a_worktree_update_record_the_activation_has_no_commit(
    test_repo: TimeSeriesRepository,
) -> None:
    _platform_win(test_repo.engine, _platform_model(1), None, hours=1)

    _tick(test_repo)

    (activation,) = _history(test_repo.engine)
    assert activation.activation.platform_commit is None


def test_before_any_platform_model_nothing_is_activated(test_repo: TimeSeriesRepository) -> None:
    _tick(test_repo)

    assert _history(test_repo.engine) == ()
    assert _desired_state_check(test_repo).status is CheckStatus.WAIT


def test_pinning_a_hand_off_that_passed_against_the_serving_model_activates_it(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    serving = _serving_platform_model(engine)
    handoff = _handoff(2)
    verdict_id = _handoff_verdict(engine, handoff, serving, Verdict.PASSED, hours=3)
    _host_ran(engine, COMMIT)
    _desire(TASK, pinned=handoff)

    _tick(test_repo)

    latest = _history(engine)[-1].activation
    assert (latest.model_sha256, latest.provenance, latest.basis, latest.basis_record_id) == (
        handoff,
        Provenance.HANDOFF,
        ActivationBasis.GATE,
        verdict_id,
    )
    assert latest.platform_commit == COMMIT
    assert ActivationStore(engine).latest(TASK) is not None
    assert _desired_state_check(test_repo).status is CheckStatus.PASS


def test_a_pass_against_a_replaced_serving_model_waits_for_its_re_evaluation(
    test_repo: TimeSeriesRepository,
) -> None:
    """Hand-off passed against A, B now serves: not activated until a pass against B."""
    engine = test_repo.engine
    a = _serving_platform_model(engine, 1)
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, a, Verdict.PASSED, hours=3)
    b = _platform_model(3)
    _activate(engine, b, _platform_win(engine, b, a, hours=4), hours=5)
    _desire(TASK, pinned=handoff)

    stale = _tick(test_repo)
    stale_check = _desired_state_check(test_repo)
    re_evaluated = _handoff_verdict(engine, handoff, b, Verdict.PASSED, hours=6)
    _tick(test_repo)

    assert ReconcileRejection.STALE_VERDICT.value in stale
    assert stale_check.status is CheckStatus.FAIL
    assert ReconcileRejection.STALE_VERDICT.value in stale_check.detail
    latest = _history(engine)[-1].activation
    assert (latest.model_sha256, latest.basis_record_id) == (handoff, re_evaluated)
    assert len(_history(engine)) == 3


def test_a_failed_re_evaluation_against_the_new_serving_model_rejects_the_pin(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    a = _serving_platform_model(engine, 1)
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, a, Verdict.PASSED, hours=3)
    b = _platform_model(3)
    _activate(engine, b, _platform_win(engine, b, a, hours=4), hours=5)
    _handoff_verdict(engine, handoff, b, Verdict.FAILED, hours=6)
    _desire(TASK, pinned=handoff)

    message = _tick(test_repo)

    assert ReconcileRejection.NO_PASSING_VERDICT.value in message
    assert _history(engine)[-1].model_sha256 == b


def test_a_pass_under_another_scorer_version_is_stale(test_repo: TimeSeriesRepository) -> None:
    engine = test_repo.engine
    serving = _serving_platform_model(engine)
    handoff = _handoff(2)
    _verdict(
        engine,
        handoff,
        serving,
        Verdict.PASSED,
        provenance=Provenance.HANDOFF,
        hours=3,
        scorer_version=0,
    )
    _desire(TASK, pinned=handoff)

    assert ReconcileRejection.STALE_VERDICT.value in _tick(test_repo)
    assert _history(engine)[-1].model_sha256 == serving


def test_while_pinned_a_winning_platform_result_stands_by_and_serves_once_unpinned(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    platform = _serving_platform_model(engine, 1)
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, platform, Verdict.PASSED, hours=3)
    _desire(TASK, pinned=handoff)
    _tick(test_repo)
    standby = _platform_model(3)
    standby_verdict = _platform_win(engine, standby, platform, hours=5)

    _tick(test_repo)
    pinned_history = _history(engine)
    _desire(TASK, pinned=None)
    verdicts_before_unpin = GateVerdictStore(engine).history(TASK)
    _tick(test_repo)

    assert pinned_history[-1].model_sha256 == handoff
    assert (
        platform_model_sha256(
            TASK, activations=ActivationStore(engine), verdicts=GateVerdictStore(engine)
        )
        == standby
    )
    latest = _history(engine)[-1].activation
    assert (latest.model_sha256, latest.provenance, latest.basis, latest.basis_record_id) == (
        standby,
        Provenance.PLATFORM,
        ActivationBasis.GATE,
        standby_verdict,
    )
    assert len(_history(engine)) == len(pinned_history) + 1
    assert GateVerdictStore(engine).history(TASK) == verdicts_before_unpin


def _not_stored(engine: Engine, serving: str) -> str:
    return "e" * 64


def _altered_after_storing(engine: Engine, serving: str) -> str:
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, serving, Verdict.PASSED, hours=3)
    with (model_directory(settings.handoffs_dir, TASK, handoff) / "model.txt").open("a") as file:
        file.write(" ")
    return handoff


def _not_servable(engine: Engine, serving: str) -> str:
    """Declares too short a horizon for the task; servable otherwise and passed the gate."""
    staging = settings.handoffs_dir / ".staging"
    shutil.copytree(GOLDEN, staging)
    path = staging / DECLARATION_FILE
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration["max_horizon_hours"] = 24
    path.write_text(json.dumps(declaration), encoding="utf-8")
    sha256 = model_directory_sha256(staging)
    target = model_directory(settings.handoffs_dir, TASK, sha256)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(target)
    _handoff_verdict(engine, sha256, serving, Verdict.PASSED, hours=3)
    return sha256


def _never_evaluated(engine: Engine, serving: str) -> str:
    return _handoff(2)


def _inconclusive(engine: Engine, serving: str) -> str:
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, serving, Verdict.INCONCLUSIVE, hours=3)
    return handoff


@pytest.mark.parametrize(
    ("pin", "rejection"),
    [
        (_not_stored, ReconcileRejection.MODEL_NOT_STORED),
        (_altered_after_storing, ReconcileRejection.SHA256_MISMATCH),
        (_not_servable, ReconcileRejection.NOT_SERVABLE),
        (_never_evaluated, ReconcileRejection.NO_PASSING_VERDICT),
        (_inconclusive, ReconcileRejection.NO_PASSING_VERDICT),
    ],
    ids=lambda value: getattr(value, "__name__", str(value)),
)
def test_an_invalid_pin_writes_no_activation_and_fails_the_smoke_check(
    test_repo: TimeSeriesRepository, pin, rejection: ReconcileRejection
) -> None:
    engine = test_repo.engine
    serving = _serving_platform_model(engine)
    before = _history(engine)
    _desire(TASK, pinned=pin(engine, serving))

    message = _tick(test_repo)
    check = _desired_state_check(test_repo)

    assert rejection.value in message
    assert _history(engine) == before
    assert check.status is CheckStatus.FAIL
    assert rejection.value in check.detail


# --- Rollback (ADR-0020 §2.5) ------------------------------------------------------------


def _hours_after(recorded: RecordedActivation) -> int:
    """Hours from ``T0`` to just after an activation the reconciler stamped with the wall clock."""
    return (recorded.activation.activated_at - T0) // timedelta(hours=1) + 1


def _served_hand_off_then_replaced(
    engine: Engine, repository: TimeSeriesRepository
) -> tuple[str, int, str]:
    """A hand-off that served, then lost to the platform model that replaced it.

    Returns the hand-off, its activation id, and the platform model now serving.
    """
    a = _serving_platform_model(engine, 1)
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, a, Verdict.PASSED, hours=3)
    _desire(TASK, pinned=handoff)
    _tick(repository)
    served = _history(engine)[-1]
    assert served.model_sha256 == handoff
    b = _platform_model(3)
    _platform_win(engine, b, a, hours=5)
    _desire(TASK, pinned=None)
    _tick(repository)
    _handoff_verdict(engine, handoff, b, Verdict.FAILED, hours=6)
    assert _history(engine)[-1].model_sha256 == b
    return handoff, served.id, b


def test_pinning_a_hand_off_that_served_before_rolls_back_without_the_gate(
    test_repo: TimeSeriesRepository,
) -> None:
    """Spec example: a SHA that served, though it lost to the serving model, rolls back."""
    engine = test_repo.engine
    handoff, served_id, _ = _served_hand_off_then_replaced(engine, test_repo)
    verdicts_before = GateVerdictStore(engine).history(TASK)
    _host_ran(engine, COMMIT)
    _desire(TASK, pinned=handoff)

    message = _tick(test_repo)

    latest = _history(engine)[-1].activation
    assert (
        latest.model_sha256,
        latest.provenance,
        latest.basis,
        latest.basis_record_id,
        latest.platform_commit,
    ) == (handoff, Provenance.HANDOFF, ActivationBasis.ROLLBACK, served_id, COMMIT)
    assert "activated" in message
    assert GateVerdictStore(engine).history(TASK) == verdicts_before
    assert _desired_state_check(test_repo).status is CheckStatus.PASS


def test_a_rollback_target_that_is_no_longer_servable_does_not_take_effect(
    test_repo: TimeSeriesRepository,
) -> None:
    """It served under an earlier platform; the task's servability rules reject it now."""
    engine = test_repo.engine
    serving = _serving_platform_model(engine)
    outdated = _not_servable(engine, serving)
    ActivationStore(engine).append(
        Activation(
            task_id=TASK,
            model_sha256=outdated,
            provenance=Provenance.HANDOFF,
            basis=ActivationBasis.GATE,
            basis_record_id=GateVerdictStore(engine).for_candidate(TASK, outdated)[-1].id,
            platform_commit=None,
            activated_at=T0 + timedelta(hours=4),
        )
    )
    _activate(engine, serving, GateVerdictStore(engine).history(TASK)[0].id, hours=5)
    before = _history(engine)
    _desire(TASK, pinned=outdated)

    message = _tick(test_repo)

    assert ReconcileRejection.NOT_SERVABLE.value in message
    assert _history(engine) == before


def test_a_platform_model_that_never_served_cannot_be_pinned(
    test_repo: TimeSeriesRepository,
) -> None:
    """It won while a hand-off was pinned, so it only stood by; pinning it is no rollback."""
    engine = test_repo.engine
    platform = _serving_platform_model(engine, 1)
    handoff = _handoff(2)
    _handoff_verdict(engine, handoff, platform, Verdict.PASSED, hours=3)
    _desire(TASK, pinned=handoff)
    _tick(test_repo)
    standby = _platform_model(3)
    _platform_win(engine, standby, platform, hours=5)
    before = _history(engine)
    _desire(TASK, pinned=standby)

    message = _tick(test_repo)

    assert ReconcileRejection.MODEL_NOT_STORED.value in message
    assert "never served" in message
    assert _history(engine) == before


def test_rolling_back_to_an_earlier_platform_model_makes_it_the_platform_model_again(
    test_repo: TimeSeriesRepository,
) -> None:
    """Later training competes against the pinned one; a pass against the replaced one is void."""
    engine = test_repo.engine
    a = _serving_platform_model(engine, 1)
    a_activation = _history(engine)[-1].id
    b = _platform_model(3)
    _activate(engine, b, _platform_win(engine, b, a, hours=3), hours=4)
    _desire(TASK, pinned=a)

    _tick(test_repo)
    rollback = _history(engine)[-1]
    voided = _platform_model(4)
    _platform_win(engine, voided, b, hours=_hours_after(rollback))

    assert (
        rollback.model_sha256,
        rollback.activation.provenance,
        rollback.activation.basis,
        rollback.activation.basis_record_id,
    ) == (a, Provenance.PLATFORM, ActivationBasis.ROLLBACK, a_activation)
    assert (
        platform_model_sha256(
            TASK, activations=ActivationStore(engine), verdicts=GateVerdictStore(engine)
        )
        == a
    )


def test_unpinning_after_a_platform_rollback_returns_to_the_current_platform_model_without_the_gate(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    a = _serving_platform_model(engine, 1)
    b = _platform_model(3)
    _activate(engine, b, _platform_win(engine, b, a, hours=3), hours=4)
    _desire(TASK, pinned=a)
    _tick(test_repo)
    c = _platform_model(4)
    c_verdict = _platform_win(engine, c, a, hours=_hours_after(_history(engine)[-1]))
    verdicts_before = GateVerdictStore(engine).history(TASK)
    _desire(TASK, pinned=None)

    _tick(test_repo)

    latest = _history(engine)[-1].activation
    assert (latest.model_sha256, latest.provenance, latest.basis, latest.basis_record_id) == (
        c,
        Provenance.PLATFORM,
        ActivationBasis.GATE,
        c_verdict,
    )
    assert GateVerdictStore(engine).history(TASK) == verdicts_before


# --- ML tasks only a pin can serve --------------------------------------------------------


def _pinned_only() -> TaskDefinition:
    return replace(deployed_task(TASK), training=None)


def test_a_task_without_training_and_without_a_pin_is_rejected(
    test_repo: TimeSeriesRepository,
) -> None:
    """CI checks the rule; bypassing it leaves the serving model serving (spec example)."""
    engine = test_repo.engine
    serving = _serving_platform_model(engine)
    before = _history(engine)

    result = platform_reconciler(engine).reconcile(
        _pinned_only(), ServingState(TASK, pinned_model=None, auto_train=False)
    )

    assert (result.outcome, result.rejection) == (
        ReconcileOutcome.REJECTED,
        ReconcileRejection.PIN_REQUIRED,
    )
    assert result.serving_sha256 == serving
    assert _history(engine) == before


def test_a_task_without_training_serves_its_pinned_hand_off_after_a_cold_start_pass(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    handoff = _handoff(2)
    verdict_id = _handoff_verdict(engine, handoff, None, Verdict.PASSED, hours=3)

    result = platform_reconciler(engine).reconcile(
        _pinned_only(), ServingState(TASK, pinned_model=handoff, auto_train=False)
    )

    assert result.outcome is ReconcileOutcome.ACTIVATED
    assert result.activation is not None
    assert (result.activation.model_sha256, result.activation.activation.basis_record_id) == (
        handoff,
        verdict_id,
    )


# --- Delisting and relisting ----------------------------------------------------------------


@pytest.fixture
def pinned_only_task_config(repo_root: Path) -> Iterator[Path]:
    """The shipped task configs under the test's repo root, the tested task without ``[training]``."""
    shipped = Path(__file__).parents[2] / "tasks"
    shutil.copytree(shipped, repo_root / "tasks")
    path = repo_root / "tasks" / f"{TASK}.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("[training]")], encoding="utf-8")
    deployed_tasks.cache_clear()
    yield path
    deployed_tasks.cache_clear()


def test_a_relisted_task_keeps_its_activations_and_can_roll_back_to_a_model_that_served(
    test_repo: TimeSeriesRepository, pinned_only_task_config: Path
) -> None:
    engine = test_repo.engine
    first = _handoff(1)
    _handoff_verdict(engine, first, None, Verdict.PASSED, hours=1)
    _desire(TASK, pinned=first, auto_train=False)
    _tick(test_repo)
    second = _handoff(2)
    _handoff_verdict(engine, second, first, Verdict.PASSED, hours=2)
    _desire(TASK, pinned=second, auto_train=False)
    _tick(test_repo)
    listed = _history(engine)
    config = pinned_only_task_config.read_text(encoding="utf-8")

    pinned_only_task_config.unlink()
    (settings.serving_dir / f"{TASK}.toml").unlink()
    deployed_tasks.cache_clear()
    delisted = _tick(test_repo)
    pinned_only_task_config.write_text(config, encoding="utf-8")
    _desire(TASK, pinned=first, auto_train=False)
    deployed_tasks.cache_clear()
    _tick(test_repo)

    assert TASK not in delisted
    assert [recorded.model_sha256 for recorded in listed] == [first, second]
    assert _history(engine)[: len(listed)] == listed
    latest = _history(engine)[-1].activation
    assert (latest.model_sha256, latest.basis, latest.basis_record_id) == (
        first,
        ActivationBasis.ROLLBACK,
        listed[0].id,
    )
    assert model_directory(settings.handoffs_dir, TASK, second).is_dir()
