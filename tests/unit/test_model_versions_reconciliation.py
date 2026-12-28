"""What ``ModelVersions.plan`` decides and ``ModelVersions.reconcile`` writes (docs/reference/ml-tasks.md §9).

Given the desired-state files, the stored artifacts and the platform records, one
reconciliation either writes one activation or none and says why (ADR-0020 §2.4, §2.5
and its 2026-11-30 notes). Records are on SQLite and files in a temporary directory.
Expected values come from the rules of ml-tasks.md §9.2 and the spec's examples.
Artifacts are copies of the golden artifact, made distinct by their declared training
cutoff.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from shiro_mlops.data.activation_store import (
    ActivationBasis,
    ActivationStore,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import model_directory
from shiro_mlops.tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.tasks.reconciler import ReconcileOutcome, ReconcileRejection, Reconciliation
from shiro_mlops.tasks.serving_state import ServingState, ServingStateError
from tests.helpers import (
    fixture_clock,
    record_activation,
    record_verdict,
    store_golden_artifact,
    write_desired_state,
)

TASK = DYNAMIC_HORIZON_FORECAST
COMMIT = "c0ffee" + "0" * 34
T0 = datetime(2026, 11, 1, 0, 0)


@dataclass(frozen=True)
class Host:
    """The records, stores and ``serving/`` of one platform host, for one ML task."""

    engine: Engine
    data: Path

    @property
    def models(self) -> ModelVersions:
        return open_model_versions(
            self.engine,
            models_root=self.data / "models",
            handoffs_root=self.data / "handoffs",
            serving_dir=self.data / "serving",
        )

    @property
    def history(self) -> tuple[RecordedActivation, ...]:
        return ActivationStore(self.engine).history(TASK)

    @property
    def latest(self) -> tuple[str, Provenance, ActivationBasis, int | None]:
        """What the newest activation serves, and by which basis and record."""
        newest = self.history[-1].activation
        return newest.model_sha256, newest.provenance, newest.basis, newest.basis_record_id

    def desire(self, *, pinned: str | None, auto_train: bool = True) -> None:
        write_desired_state(self.data / "serving", TASK, pinned=pinned, auto_train=auto_train)

    def reconcile(self, task: TaskDefinition | None = None) -> Reconciliation:
        return self.models.reconcile(task or deployed_task(TASK))

    def plan(self, task: TaskDefinition | None = None) -> Reconciliation:
        return self.models.plan(task or deployed_task(TASK))

    def platform_model(self, cutoff_hour: int) -> str:
        return store_golden_artifact(
            self.data / "models", TASK, training_cutoff=f"2026-09-20T{cutoff_hour:02d}:00:00"
        )

    def handoff(self, cutoff_hour: int, *, max_horizon_hours: int = 168) -> str:
        return store_golden_artifact(
            self.data / "handoffs",
            TASK,
            training_cutoff=f"2026-09-20T{cutoff_hour:02d}:00:00",
            max_horizon_hours=max_horizon_hours,
            provenance={
                "origin": "handoff",
                "freeze_sha256": "f" * 64,
                "frozen_at": "2026-09-21T00:00:00",
                "source_revision": "a" * 40,
                "study_directory": "lab/2026-09-21-recipe-study",
            },
        )

    def platform_win(self, candidate: str, opponent: str | None, *, hours: int) -> int:
        return record_verdict(self.engine, TASK, candidate, opponent, at=_at(hours)).id

    def handoff_verdict(
        self,
        candidate: str,
        opponent: str | None,
        verdict: Verdict = Verdict.PASSED,
        *,
        hours: int,
        scorer_version: int = 1,
    ) -> int:
        return record_verdict(
            self.engine,
            TASK,
            candidate,
            opponent,
            verdict,
            provenance=Provenance.HANDOFF,
            at=_at(hours),
            scorer_version=scorer_version,
        ).id

    def activate(
        self,
        sha256: str,
        verdict_id: int,
        *,
        hours: int,
        provenance: Provenance = Provenance.PLATFORM,
    ) -> int:
        """Write an activation as an earlier reconciliation would have; return its id."""
        return record_activation(
            self.engine,
            TASK,
            sha256,
            provenance=provenance,
            basis_record_id=verdict_id,
            at=_at(hours),
        ).id

    def serving_platform_model(self, cutoff_hour: int = 1) -> str:
        """A platform model that won its cold start and serves."""
        sha256 = self.platform_model(cutoff_hour)
        self.activate(sha256, self.platform_win(sha256, None, hours=1), hours=2)
        return sha256

    def ran(self, commit: str) -> None:
        """Record that the host was updated to ``commit``."""
        WorktreeUpdateStore(self.engine).append(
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


def _at(hours: int) -> datetime:
    return T0 + timedelta(hours=hours)


def _hours_after(recorded: RecordedActivation) -> int:
    """Hours from ``T0`` to just after an activation ``reconcile`` stamped with the wall clock."""
    return (recorded.activation.activated_at - T0) // timedelta(hours=1) + 1


@pytest.fixture
def host(sqlite_engine: Engine, tmp_path: Path) -> Host:
    """A host that pins nothing and has neither models nor records."""
    host = Host(sqlite_engine, tmp_path)
    host.desire(pinned=None)
    return host


def test_a_platform_result_that_won_the_gate_is_activated_with_the_hosts_commit(host: Host) -> None:
    winner = host.platform_model(1)
    verdict_id = host.platform_win(winner, None, hours=1)
    host.ran(COMMIT)

    result = host.reconcile()

    (activation,) = host.history
    assert host.latest == (winner, Provenance.PLATFORM, ActivationBasis.GATE, verdict_id)
    assert activation.activation.platform_commit == COMMIT
    assert (result.outcome, result.activation) == (ReconcileOutcome.ACTIVATED, activation)
    assert (result.desired_sha256, result.serving_sha256) == (winner, winner)


def test_a_platform_model_that_already_serves_is_in_effect_and_writes_nothing(host: Host) -> None:
    serving = host.serving_platform_model()
    before = host.history

    result = host.reconcile()

    assert (result.outcome, result.desired_sha256) == (ReconcileOutcome.IN_EFFECT, serving)
    assert host.history == before


def test_a_plan_names_the_model_reconcile_would_activate_and_writes_nothing(host: Host) -> None:
    serving = host.serving_platform_model()
    winner = host.platform_model(2)
    host.platform_win(winner, serving, hours=3)
    before = host.history

    plan = host.plan()

    assert (plan.outcome, plan.desired_sha256, plan.serving_sha256) == (
        ReconcileOutcome.PENDING,
        winner,
        serving,
    )
    assert plan.activation is None
    assert host.history == before
    assert host.reconcile().outcome is ReconcileOutcome.ACTIVATED


def test_a_plan_for_a_desired_state_the_caller_read_does_not_read_the_file(host: Host) -> None:
    serving = host.serving_platform_model()
    (host.data / "serving" / f"{TASK}.toml").unlink()

    plan = host.models.plan(
        deployed_task(TASK), ServingState(TASK, pinned_model=serving, auto_train=True)
    )

    assert plan.outcome is ReconcileOutcome.IN_EFFECT
    with pytest.raises(ServingStateError):
        host.plan()
    with pytest.raises(ServingStateError):
        host.reconcile()


def test_without_a_worktree_update_record_the_activation_has_no_commit(host: Host) -> None:
    host.platform_win(host.platform_model(1), None, hours=1)

    host.reconcile()

    (activation,) = host.history
    assert activation.activation.platform_commit is None


def test_before_any_platform_model_nothing_is_activated(host: Host) -> None:
    result = host.reconcile()

    assert (result.outcome, result.desired_sha256) == (ReconcileOutcome.NOTHING_TO_SERVE, None)
    assert host.history == ()


def test_pinning_a_hand_off_that_passed_against_the_serving_model_activates_it(host: Host) -> None:
    serving = host.serving_platform_model()
    handoff = host.handoff(2)
    verdict_id = host.handoff_verdict(handoff, serving, hours=3)
    host.ran(COMMIT)
    host.desire(pinned=handoff)

    host.reconcile()

    assert host.latest == (handoff, Provenance.HANDOFF, ActivationBasis.GATE, verdict_id)
    assert host.history[-1].activation.platform_commit == COMMIT
    assert host.reconcile().outcome is ReconcileOutcome.IN_EFFECT


def _passed_then_the_serving_model_was_replaced(host: Host) -> tuple[str, str]:
    """A pinned hand-off that passed against A while B now serves; return the hand-off and B."""
    a = host.serving_platform_model(1)
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, a, hours=3)
    b = host.platform_model(3)
    host.activate(b, host.platform_win(b, a, hours=4), hours=5)
    host.desire(pinned=handoff)
    return handoff, b


def test_a_pass_against_a_replaced_serving_model_waits_for_its_re_evaluation(host: Host) -> None:
    """Hand-off passed against A, B now serves: not activated until a pass against B."""
    handoff, b = _passed_then_the_serving_model_was_replaced(host)

    stale = host.reconcile()
    after_stale = host.history
    re_evaluated = host.handoff_verdict(handoff, b, hours=6)
    host.reconcile()

    assert (stale.outcome, stale.rejection) == (
        ReconcileOutcome.REJECTED,
        ReconcileRejection.STALE_VERDICT,
    )
    assert after_stale[-1].model_sha256 == b
    assert host.latest == (handoff, Provenance.HANDOFF, ActivationBasis.GATE, re_evaluated)
    assert len(host.history) == len(after_stale) + 1


def test_a_failed_re_evaluation_against_the_new_serving_model_rejects_the_pin(host: Host) -> None:
    handoff, b = _passed_then_the_serving_model_was_replaced(host)
    host.handoff_verdict(handoff, b, Verdict.FAILED, hours=6)

    result = host.reconcile()

    assert result.rejection is ReconcileRejection.NO_PASSING_VERDICT
    assert host.history[-1].model_sha256 == b


def test_a_pass_under_another_scorer_version_is_stale(host: Host) -> None:
    serving = host.serving_platform_model()
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, serving, hours=3, scorer_version=0)
    host.desire(pinned=handoff)

    result = host.reconcile()

    assert result.rejection is ReconcileRejection.STALE_VERDICT
    assert host.history[-1].model_sha256 == serving


def test_another_packages_pass_does_not_let_a_pin_take_effect(host: Host) -> None:
    serving = host.serving_platform_model()
    host.handoff_verdict(host.handoff(2), serving, hours=3)
    host.desire(pinned=host.handoff(3))

    assert host.reconcile().rejection is ReconcileRejection.NO_PASSING_VERDICT


def test_while_pinned_a_winning_platform_result_stands_by_and_serves_once_unpinned(
    host: Host,
) -> None:
    platform = host.serving_platform_model(1)
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, platform, hours=3)
    host.desire(pinned=handoff)
    host.reconcile()
    standby = host.platform_model(3)
    standby_verdict = host.platform_win(standby, platform, hours=5)

    host.reconcile()
    pinned_history = host.history
    host.desire(pinned=None)
    verdicts_before_unpin = GateVerdictStore(host.engine).history(TASK)
    host.reconcile()

    assert pinned_history[-1].model_sha256 == handoff
    assert host.models.snapshot(TASK).platform_sha256 == standby
    assert host.latest == (standby, Provenance.PLATFORM, ActivationBasis.GATE, standby_verdict)
    assert len(host.history) == len(pinned_history) + 1
    assert GateVerdictStore(host.engine).history(TASK) == verdicts_before_unpin


def _not_stored(host: Host, serving: str) -> str:
    return "e" * 64


def _altered_after_storing(host: Host, serving: str) -> str:
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, serving, hours=3)
    with (model_directory(host.data / "handoffs", TASK, handoff) / "model.txt").open("a") as file:
        file.write(" ")
    return handoff


def _not_servable(host: Host, serving: str) -> str:
    """Declares too short a horizon for the task; servable otherwise and passed the gate."""
    handoff = host.handoff(2, max_horizon_hours=24)
    host.handoff_verdict(handoff, serving, hours=3)
    return handoff


def _never_evaluated(host: Host, serving: str) -> str:
    return host.handoff(2)


def _inconclusive(host: Host, serving: str) -> str:
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, serving, Verdict.INCONCLUSIVE, hours=3)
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
def test_an_invalid_pin_writes_no_activation_and_says_why(
    host: Host, pin, rejection: ReconcileRejection
) -> None:
    serving = host.serving_platform_model()
    before = host.history
    pinned = pin(host, serving)
    host.desire(pinned=pinned)

    plan = host.plan()
    result = host.reconcile()

    assert (result.outcome, result.rejection) == (ReconcileOutcome.REJECTED, rejection)
    assert (result.desired_sha256, result.serving_sha256) == (pinned, serving)
    assert plan == result
    assert host.history == before


def test_the_hash_is_checked_before_the_verdict_and_the_verdict_before_servability(
    host: Host,
) -> None:
    """A package breaking several conditions is rejected for the first in the order of §9.2."""
    serving = host.serving_platform_model()
    pinned = host.handoff(2, max_horizon_hours=24)
    host.desire(pinned=pinned)

    not_judged = host.plan().rejection
    with (model_directory(host.data / "handoffs", TASK, pinned) / "model.txt").open("a") as file:
        file.write(" ")
    altered = host.plan().rejection

    assert not_judged is ReconcileRejection.NO_PASSING_VERDICT
    assert altered is ReconcileRejection.SHA256_MISMATCH
    assert host.history[-1].model_sha256 == serving


def test_pinning_a_hand_off_that_served_before_rolls_back_without_the_gate(host: Host) -> None:
    """Spec example: a SHA that served, though it lost to the serving model, rolls back."""
    a = host.serving_platform_model(1)
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, a, hours=3)
    host.desire(pinned=handoff)
    host.reconcile()
    served = host.history[-1]
    b = host.platform_model(3)
    host.platform_win(b, a, hours=5)
    host.desire(pinned=None)
    host.reconcile()
    host.handoff_verdict(handoff, b, Verdict.FAILED, hours=6)
    verdicts_before = GateVerdictStore(host.engine).history(TASK)
    host.ran(COMMIT)
    host.desire(pinned=handoff)

    result = host.reconcile()

    assert (served.model_sha256, host.history[-2].model_sha256) == (handoff, b)
    assert result.outcome is ReconcileOutcome.ACTIVATED
    assert host.latest == (handoff, Provenance.HANDOFF, ActivationBasis.ROLLBACK, served.id)
    assert host.history[-1].activation.platform_commit == COMMIT
    assert GateVerdictStore(host.engine).history(TASK) == verdicts_before


def test_a_rollback_target_that_is_no_longer_servable_does_not_take_effect(host: Host) -> None:
    """It served under an earlier platform; the task's servability rules reject it now."""
    serving = host.serving_platform_model()
    outdated = host.handoff(2, max_horizon_hours=24)
    passed = host.handoff_verdict(outdated, serving, hours=3)
    host.activate(outdated, passed, hours=4, provenance=Provenance.HANDOFF)
    host.activate(serving, 1, hours=5)
    before = host.history
    host.desire(pinned=outdated)

    result = host.reconcile()

    assert result.rejection is ReconcileRejection.NOT_SERVABLE
    assert host.history == before


def test_a_platform_model_that_never_served_cannot_be_pinned(host: Host) -> None:
    """It won while a hand-off was pinned, so it only stood by; pinning it is no rollback."""
    platform = host.serving_platform_model(1)
    handoff = host.handoff(2)
    host.handoff_verdict(handoff, platform, hours=3)
    host.desire(pinned=handoff)
    host.reconcile()
    standby = host.platform_model(3)
    host.platform_win(standby, platform, hours=5)
    before = host.history
    host.desire(pinned=standby)

    result = host.reconcile()

    assert result.rejection is ReconcileRejection.MODEL_NOT_STORED
    assert "never served" in result.detail
    assert host.history == before


def test_rolling_back_to_an_earlier_platform_model_makes_it_the_platform_model_again(
    host: Host,
) -> None:
    """Later training competes against the pinned one; a pass against the replaced one is void."""
    a = host.serving_platform_model(1)
    a_activation = host.history[-1].id
    b = host.platform_model(3)
    host.activate(b, host.platform_win(b, a, hours=3), hours=4)
    host.desire(pinned=a)

    host.reconcile()
    host.platform_win(host.platform_model(4), b, hours=_hours_after(host.history[-1]))

    assert host.latest == (a, Provenance.PLATFORM, ActivationBasis.ROLLBACK, a_activation)
    assert host.models.snapshot(TASK).platform_sha256 == a


def test_unpinning_after_a_platform_rollback_returns_to_the_current_platform_model_without_the_gate(
    host: Host,
) -> None:
    a = host.serving_platform_model(1)
    b = host.platform_model(3)
    host.activate(b, host.platform_win(b, a, hours=3), hours=4)
    host.desire(pinned=a)
    host.reconcile()
    c = host.platform_model(4)
    c_verdict = host.platform_win(c, a, hours=_hours_after(host.history[-1]))
    verdicts_before = GateVerdictStore(host.engine).history(TASK)
    host.desire(pinned=None)

    host.reconcile()

    assert host.latest == (c, Provenance.PLATFORM, ActivationBasis.GATE, c_verdict)
    assert GateVerdictStore(host.engine).history(TASK) == verdicts_before


def _pinned_only() -> TaskDefinition:
    return replace(deployed_task(TASK), training=None)


def test_a_task_without_training_and_without_a_pin_is_rejected(host: Host) -> None:
    """CI checks the rule; bypassing it leaves the serving model serving (spec example)."""
    serving = host.serving_platform_model()
    before = host.history
    host.desire(pinned=None, auto_train=False)

    result = host.reconcile(_pinned_only())

    assert (result.outcome, result.rejection) == (
        ReconcileOutcome.REJECTED,
        ReconcileRejection.PIN_REQUIRED,
    )
    assert result.serving_sha256 == serving
    assert host.history == before


def test_a_task_without_training_serves_its_pinned_hand_off_after_a_cold_start_pass(
    host: Host,
) -> None:
    handoff = host.handoff(2)
    verdict_id = host.handoff_verdict(handoff, None, hours=3)
    host.desire(pinned=handoff, auto_train=False)

    result = host.reconcile(_pinned_only())

    assert result.outcome is ReconcileOutcome.ACTIVATED
    assert host.latest == (handoff, Provenance.HANDOFF, ActivationBasis.GATE, verdict_id)


def test_a_relisted_task_can_roll_back_to_a_model_that_served_before_it_was_delisted(
    host: Host,
) -> None:
    """Delisting removes only its config and desired state; its records and models stay."""
    first = host.handoff(1)
    host.handoff_verdict(first, None, hours=1)
    host.desire(pinned=first, auto_train=False)
    host.reconcile(_pinned_only())
    second = host.handoff(2)
    host.handoff_verdict(second, first, hours=2)
    host.desire(pinned=second, auto_train=False)
    host.reconcile(_pinned_only())
    listed = host.history

    (host.data / "serving" / f"{TASK}.toml").unlink()
    host.desire(pinned=first, auto_train=False)
    host.reconcile(_pinned_only())

    assert [recorded.model_sha256 for recorded in listed] == [first, second]
    assert host.history[:-1] == listed
    assert host.latest == (first, Provenance.HANDOFF, ActivationBasis.ROLLBACK, listed[0].id)
    assert model_directory(host.data / "handoffs", TASK, second).is_dir()


def test_an_invalid_desired_state_is_the_reason_even_when_the_records_cannot_be_read(
    tmp_path: Path,
) -> None:
    """The readiness check reports this error; the database's would hide which file to fix."""
    host = Host(create_engine(f"sqlite:///{tmp_path / 'no-such-directory' / 'db'}"), tmp_path)

    with pytest.raises(ServingStateError):
        host.plan()
    host.desire(pinned=None)
    with pytest.raises(OperationalError):
        host.plan()
