"""The activation log: one append-only row per change of a task's serving model (ADR-0020 §2.4)."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
)

TASK = "sample_task"
OTHER_TASK = "other_task"
FIRST = "a" * 64
SECOND = "b" * 64


def _activation(
    sha256: str,
    *,
    task_id: str = TASK,
    basis: ActivationBasis = ActivationBasis.GRANDFATHERED,
    basis_record_id: int | None = None,
    platform_commit: str | None = None,
) -> Activation:
    return Activation(
        task_id=task_id,
        model_sha256=sha256,
        provenance=Provenance.PLATFORM,
        basis=basis,
        basis_record_id=basis_record_id,
        platform_commit=platform_commit,
        activated_at=datetime(2026, 12, 2, 9, 30),
    )


def test_a_task_without_activations_has_no_latest(sqlite_engine: Engine) -> None:
    store = ActivationStore(sqlite_engine)

    assert store.latest(TASK) is None
    assert store.history(TASK) == ()


def test_latest_is_the_newest_activation_of_that_task(sqlite_engine: Engine) -> None:
    store = ActivationStore(sqlite_engine)
    first = store.append(_activation(FIRST))
    store.append(_activation(FIRST, task_id=OTHER_TASK))
    second = store.append(_activation(SECOND, platform_commit="c" * 40))

    assert store.latest(TASK) == second
    assert second.activation == _activation(SECOND, platform_commit="c" * 40)
    assert store.history(TASK) == (first, second)
    assert first.id < second.id


def test_a_rollback_refers_to_the_earlier_activation_it_restores(sqlite_engine: Engine) -> None:
    store = ActivationStore(sqlite_engine)
    first = store.append(_activation(FIRST))
    store.append(_activation(SECOND))

    rollback = store.append(
        _activation(FIRST, basis=ActivationBasis.ROLLBACK, basis_record_id=first.id)
    )

    assert store.latest(TASK) == rollback
    assert rollback.activation.basis_record_id == first.id


@pytest.mark.parametrize(
    ("basis", "basis_record_id"),
    [
        (ActivationBasis.GRANDFATHERED, 1),
        (ActivationBasis.GATE, None),
        (ActivationBasis.ROLLBACK, None),
    ],
)
def test_only_gate_and_rollback_refer_to_a_record(
    basis: ActivationBasis, basis_record_id: int | None
) -> None:
    with pytest.raises(ValueError, match="basis_record_id"):
        _activation(FIRST, basis=basis, basis_record_id=basis_record_id)


def test_a_model_is_named_by_its_full_sha256() -> None:
    with pytest.raises(ValueError, match="model_sha256"):
        _activation("ABC")


def test_grandfathering_only_registers_platform_models() -> None:
    with pytest.raises(ValueError, match="grandfathered"):
        Activation(
            task_id=TASK,
            model_sha256=FIRST,
            provenance=Provenance.HANDOFF,
            basis=ActivationBasis.GRANDFATHERED,
            basis_record_id=None,
            platform_commit=None,
            activated_at=datetime(2026, 12, 2, 9, 30),
        )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE activation SET model_sha256 = 'c'",
        "DELETE FROM activation",
    ],
)
def test_activations_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    store = ActivationStore(sqlite_engine)
    recorded = store.append(_activation(FIRST))

    with pytest.raises(DatabaseError, match="activation is append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))

    assert store.latest(TASK) == recorded
