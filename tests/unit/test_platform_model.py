"""Which model is the platform model, derived from the platform records (ADR-0020 §2.4, docs/reference/ml-tasks.md §8.4).

The newest of: a platform training result's ``passed`` verdict whose opponent was then
the platform model, a ``rollback`` activation of a platform model, a ``grandfathered`` one.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import (
    ActivationBasis,
    ActivationStore,
    Provenance,
)
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.ml_tasks.platform_model import platform_model
from tests.helpers import activation, gate_verdict

TASK = "sample_task"
A, B, C, H = "a" * 64, "b" * 64, "c" * 64, "d" * 64
T0 = datetime(2026, 12, 1, 0, 0)


@pytest.fixture
def activations(sqlite_engine: Engine) -> ActivationStore:
    return ActivationStore(sqlite_engine)


@pytest.fixture
def verdicts(sqlite_engine: Engine) -> GateVerdictStore:
    return GateVerdictStore(sqlite_engine)


def _platform(activations: ActivationStore, verdicts: GateVerdictStore) -> str | None:
    found = platform_model(TASK, activations=activations, verdicts=verdicts)
    return None if found is None else found.sha256


def _activate(
    activations: ActivationStore,
    sha256: str,
    hours: int,
    *,
    basis: ActivationBasis = ActivationBasis.GRANDFATHERED,
    basis_record_id: int | None = None,
    provenance: Provenance = Provenance.PLATFORM,
) -> int:
    return activations.append(
        activation(
            TASK,
            sha256,
            provenance=provenance,
            basis=basis,
            basis_record_id=basis_record_id,
            at=T0 + timedelta(hours=hours),
        )
    ).id


def _verdict(
    verdicts: GateVerdictStore,
    candidate: str,
    opponent: str | None,
    hours: int,
    *,
    verdict: Verdict = Verdict.PASSED,
    provenance: Provenance = Provenance.PLATFORM,
) -> int:
    return verdicts.append(
        gate_verdict(
            TASK,
            candidate,
            opponent,
            verdict,
            provenance=provenance,
            at=T0 + timedelta(hours=hours),
        )
    ).id


def test_a_task_without_records_has_no_platform_model(activations, verdicts) -> None:
    assert _platform(activations, verdicts) is None


def test_a_grandfathered_model_is_the_platform_model(activations, verdicts) -> None:
    _activate(activations, A, 0)

    assert _platform(activations, verdicts) == A


def test_a_platform_result_that_passed_against_the_platform_model_replaces_it(
    activations, verdicts
) -> None:
    _activate(activations, A, 0)
    _verdict(verdicts, B, A, 1)

    assert _platform(activations, verdicts) == B


def test_a_cold_start_pass_against_the_naive_baseline_makes_the_first_platform_model(
    activations, verdicts
) -> None:
    _verdict(verdicts, A, None, 1)

    assert _platform(activations, verdicts) == A


def test_a_pass_against_a_model_that_was_no_longer_the_platform_model_does_not_count(
    activations, verdicts
) -> None:
    _activate(activations, A, 0)
    _verdict(verdicts, B, A, 1)
    _verdict(verdicts, C, A, 2)

    assert _platform(activations, verdicts) == B


def test_failed_inconclusive_and_handoff_verdicts_never_change_the_platform_model(
    activations, verdicts
) -> None:
    _activate(activations, A, 0)
    _verdict(verdicts, B, A, 1, verdict=Verdict.FAILED)
    _verdict(verdicts, C, A, 2, verdict=Verdict.INCONCLUSIVE)
    passed = _verdict(verdicts, H, A, 3, provenance=Provenance.HANDOFF)
    _activate(
        activations,
        H,
        4,
        basis=ActivationBasis.GATE,
        basis_record_id=passed,
        provenance=Provenance.HANDOFF,
    )

    assert _platform(activations, verdicts) == A


def test_a_rollback_to_a_platform_model_makes_it_the_platform_model(activations, verdicts) -> None:
    first = _activate(activations, A, 0)
    _verdict(verdicts, B, A, 1)
    _activate(activations, A, 2, basis=ActivationBasis.ROLLBACK, basis_record_id=first)

    assert _platform(activations, verdicts) == A
