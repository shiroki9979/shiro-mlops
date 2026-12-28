"""What one task's snapshot of model versions answers (docs/reference/ml-tasks.md §4.2).

``TaskModelVersions`` derives every answer from the records it is given, so those tests
use no database; ``open_model_versions`` is tested on SQLite and a temporary directory.
Expected values come from #533, #534 and ADR-0020 §2.4 to §2.6. What
``ModelVersions.plan`` and ``reconcile`` decide is tested in
``tests/unit/test_model_versions_reconciliation.py``.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    Provenance,
    RecordedActivation,
)
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
)
from shiro_mlops.tasks.model_store import model_directory
from shiro_mlops.tasks.model_versions import ModelVersions, TaskModelVersions, open_model_versions
from shiro_mlops.tasks.platform_model import PlatformModel
from shiro_mlops.tasks.serving_state import ServingState, ServingStateError
from tests.helpers import (
    activation,
    gate_verdict,
    record_activation,
    record_verdict,
    store_named_model,
    write_desired_state,
)

TASK = "sample_task"
A, B, H = "a" * 64, "b" * 64, "d" * 64
T0 = datetime(2026, 12, 1, 0, 0)


def _versions(
    *activations: Activation,
    verdicts: tuple[GateVerdict, ...] = (),
    stored: tuple[tuple[Provenance, str], ...] = (),
) -> TaskModelVersions:
    """The snapshot of these records, their ids counted from 1 in the order given."""
    return TaskModelVersions(
        TASK,
        history=tuple(RecordedActivation(i, a) for i, a in enumerate(activations, start=1)),
        verdicts=tuple(RecordedGateVerdict(i, v) for i, v in enumerate(verdicts, start=1)),
        stored=frozenset(stored),
    )


def _at(hours: int) -> datetime:
    return T0 + timedelta(hours=hours)


def test_a_task_without_records_has_no_model_version() -> None:
    versions = _versions()

    assert versions.serving is None
    assert versions.serving_sha256 is None
    assert versions.platform is None
    assert versions.platform_sha256 is None
    assert not versions.served(A)
    assert versions.latest_activation(A) is None
    assert not versions.is_stored(A, Provenance.PLATFORM)
    assert versions.rollback_sha256s == ()


def test_a_platform_model_that_has_not_served_yet_is_no_serving_model_and_no_rollback() -> None:
    versions = _versions(
        verdicts=(gate_verdict(TASK, A, at=_at(1)),), stored=((Provenance.PLATFORM, A),)
    )

    assert versions.platform == PlatformModel(A, ActivationBasis.GATE, 1)
    assert versions.platform_sha256 == A
    assert versions.serving is None
    assert not versions.served(A)
    assert versions.is_stored(A, Provenance.PLATFORM)
    assert versions.rollback_sha256s == ()


def test_an_activated_platform_model_serves_and_is_the_platform_model() -> None:
    versions = _versions(
        activation(TASK, A, basis_record_id=1, at=_at(2)),
        verdicts=(gate_verdict(TASK, A, at=_at(1)),),
        stored=((Provenance.PLATFORM, A),),
    )

    assert versions.serving == RecordedActivation(
        1, activation(TASK, A, basis_record_id=1, at=_at(2))
    )
    assert versions.serving_sha256 == A
    assert versions.platform_sha256 == A
    assert versions.served(A)
    assert versions.rollback_sha256s == (A,)


def test_a_pinned_hand_off_serves_while_the_platform_model_stands_by() -> None:
    versions = _versions(
        activation(TASK, A, at=_at(0)),
        activation(TASK, H, provenance=Provenance.HANDOFF, basis_record_id=1, at=_at(2)),
        verdicts=(
            gate_verdict(TASK, H, A, provenance=Provenance.HANDOFF, at=_at(1)),
            gate_verdict(TASK, B, A, at=_at(3)),
        ),
        stored=((Provenance.PLATFORM, A), (Provenance.PLATFORM, B), (Provenance.HANDOFF, H)),
    )

    assert versions.serving is not None
    assert versions.serving.model_sha256 == H
    assert versions.serving.activation.provenance is Provenance.HANDOFF
    assert versions.platform_sha256 == B
    assert not versions.served(B)
    assert versions.is_stored(H, Provenance.HANDOFF)
    assert not versions.is_stored(H, Provenance.PLATFORM)
    assert versions.stored_sha256s(Provenance.PLATFORM) == (A, B)
    assert versions.stored_sha256s(Provenance.HANDOFF) == (H,)
    assert versions.rollback_sha256s == (A, H)


def test_after_a_rollback_the_earlier_model_serves_and_is_the_platform_model_again() -> None:
    versions = _versions(
        activation(TASK, A, at=_at(0)),
        activation(TASK, B, basis_record_id=1, at=_at(2)),
        activation(TASK, A, basis=ActivationBasis.ROLLBACK, basis_record_id=1, at=_at(3)),
        verdicts=(gate_verdict(TASK, B, A, at=_at(1)),),
        stored=((Provenance.PLATFORM, A), (Provenance.PLATFORM, B)),
    )

    assert versions.serving_sha256 == A
    assert versions.platform == PlatformModel(A, ActivationBasis.ROLLBACK, 1)
    latest = versions.latest_activation(A)
    assert latest is not None
    assert latest.id == 3
    assert versions.served(B)
    assert versions.rollback_sha256s == (A, B)


def test_a_model_that_served_and_was_cleaned_up_still_served_but_is_no_rollback() -> None:
    versions = _versions(
        activation(TASK, A, at=_at(0)),
        activation(TASK, B, basis_record_id=1, at=_at(2)),
        verdicts=(gate_verdict(TASK, B, A, at=_at(1)),),
        stored=((Provenance.PLATFORM, B),),
    )

    assert versions.served(A)
    latest = versions.latest_activation(A)
    assert latest is not None
    assert latest.id == 1
    assert not versions.is_stored(A, Provenance.PLATFORM)
    assert versions.rollback_sha256s == (B,)


def _opened(engine: Engine, tmp_path: Path) -> ModelVersions:
    """Its desired-state directory never exists: no snapshot reads one."""
    return open_model_versions(
        engine,
        models_root=tmp_path / "models",
        handoffs_root=tmp_path / "handoffs",
        serving_dir=tmp_path / "serving",
    )


def test_a_task_nothing_was_ever_stored_or_recorded_for_has_an_empty_snapshot(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    assert _opened(sqlite_engine, tmp_path).snapshot(TASK) == _versions()
    assert not (tmp_path / "models").exists()


def test_a_snapshot_reads_one_tasks_records_and_both_stores(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    platform = store_named_model(tmp_path / "models", TASK, "platform")
    handoff = store_named_model(tmp_path / "handoffs", TASK, "handoff")
    other = store_named_model(tmp_path / "models", "other_task", "other")
    won = record_verdict(sqlite_engine, TASK, platform, at=_at(1))
    record_activation(sqlite_engine, TASK, platform, basis_record_id=won.id, at=_at(2))
    passed = record_verdict(
        sqlite_engine, TASK, handoff, platform, provenance=Provenance.HANDOFF, at=_at(3)
    )
    pinned = record_activation(
        sqlite_engine,
        TASK,
        handoff,
        provenance=Provenance.HANDOFF,
        basis_record_id=passed.id,
        at=_at(4),
    )
    record_activation(sqlite_engine, "other_task", other, at=_at(5))

    versions = _opened(sqlite_engine, tmp_path).snapshot(TASK)

    assert versions.serving == pinned
    assert versions.platform == PlatformModel(platform, ActivationBasis.GATE, won.id)
    assert versions.rollback_sha256s == (platform, handoff)
    assert not versions.served(other)
    assert not versions.is_stored(other, Provenance.PLATFORM)


def test_a_snapshot_keeps_its_answers_when_records_and_directories_change_afterwards(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    models = _opened(sqlite_engine, tmp_path)
    old = store_named_model(tmp_path / "models", TASK, "old")
    new = store_named_model(tmp_path / "models", TASK, "new")
    record_activation(sqlite_engine, TASK, old, at=_at(0))
    before = models.snapshot(TASK)

    record_verdict(sqlite_engine, TASK, new, old, at=_at(1))
    record_activation(sqlite_engine, TASK, new, basis_record_id=1, at=_at(2))
    shutil.rmtree(model_directory(tmp_path / "models", TASK, old))

    assert (before.serving_sha256, before.platform_sha256) == (old, old)
    assert before.rollback_sha256s == (old,)
    after = models.snapshot(TASK)
    assert (after.serving_sha256, after.platform_sha256) == (new, new)
    assert after.served(old)
    assert after.rollback_sha256s == (new,)


def test_a_model_stored_while_the_records_are_read_is_not_listed_without_its_verdict(
    sqlite_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listed without its verdict it would look like a replaced model, and retention would delete it."""
    read = GateVerdictStore.history

    def training_wins_after_the_read(
        store: GateVerdictStore, task_id: str
    ) -> tuple[RecordedGateVerdict, ...]:
        verdicts = read(store, task_id)
        winner = store_named_model(tmp_path / "models", TASK, "winner")
        record_verdict(sqlite_engine, TASK, winner, at=_at(1))
        return verdicts

    monkeypatch.setattr(GateVerdictStore, "history", training_wins_after_the_read)

    versions = _opened(sqlite_engine, tmp_path).snapshot(TASK)

    assert versions.platform is None
    assert versions.stored_sha256s(Provenance.PLATFORM) == ()


def test_the_desired_state_is_read_again_each_time_it_is_asked_for(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    models = _opened(sqlite_engine, tmp_path)
    write_desired_state(tmp_path / "serving", TASK, pinned=A)
    pinned = models.desired_state(TASK)
    write_desired_state(tmp_path / "serving", TASK, auto_train=False)

    assert pinned == ServingState(TASK, pinned_model=A, auto_train=True)
    assert models.desired_state(TASK) == ServingState(TASK, pinned_model=None, auto_train=False)


@pytest.mark.parametrize(
    "content",
    [None, "pinned_model = \n", "auto_train = 'yes'\n"],
    ids=["missing", "not TOML", "breaks the schema"],
)
def test_an_unreadable_desired_state_fails_only_the_questions_that_need_it(
    sqlite_engine: Engine, tmp_path: Path, content: str | None
) -> None:
    models = _opened(sqlite_engine, tmp_path)
    serving = store_named_model(tmp_path / "models", TASK, "serving")
    won = record_verdict(sqlite_engine, TASK, serving, at=_at(1))
    record_activation(sqlite_engine, TASK, serving, basis_record_id=won.id, at=_at(2))
    if content is not None:
        write_desired_state(tmp_path / "serving", TASK)
        (tmp_path / "serving" / f"{TASK}.toml").write_text(content, encoding="utf-8")

    versions = models.snapshot(TASK)

    assert (versions.serving_sha256, versions.platform_sha256) == (serving, serving)
    with pytest.raises(ServingStateError, match=f"serving/{TASK}.toml"):
        models.desired_state(TASK)
