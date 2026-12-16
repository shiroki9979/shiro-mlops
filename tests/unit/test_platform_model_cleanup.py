"""Platform model retention (ADR-0020 §2.6): which stored platform models are removed.

The daily cleanup removes what retention no longer keeps; a gate winner's training run
removes the platform model it replaced at once when that one never served.

Expected values follow the ticket's acceptance criteria and the spec's example ("a
platform model standing by while pinned is not removed, however long it has not
served"). Records are written with explicit times; ``NOW`` is when the cleanup runs.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
)
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.tasks.model_store import ModelStore, model_directory, model_directory_sha256
from shiro_mlops.tasks.retention import (
    TaskRetention,
    clean_platform_models,
    remove_replaced_platform_model,
)
from shiro_mlops.tasks.serving_state import ServingState

TASK = "sample_task"
NOW = datetime(2026, 12, 1, 3, 0)
PINNED_HANDOFF = "0" * 64


@pytest.fixture
def models(tmp_path: Path, sqlite_engine: Engine) -> ModelStore:
    return ModelStore(
        tmp_path / "models", ActivationStore(sqlite_engine), handoffs_root=tmp_path / "handoffs"
    )


def _stored(root: Path, name: str) -> str:
    """Store a model directory whose only file says ``name``; return its SHA-256."""
    staging = root / ".staging"
    staging.mkdir(parents=True)
    (staging / "model.txt").write_text(name, encoding="utf-8")
    sha256 = model_directory_sha256(staging)
    target = model_directory(root, TASK, sha256)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(target)
    return sha256


def _won(engine: Engine, candidate: str, opponent: str | None, *, days_ago: float) -> int:
    """A platform training result passed the gate, which made it the platform model."""
    at = NOW - timedelta(days=days_ago)
    return (
        GateVerdictStore(engine)
        .append(
            GateVerdict(
                task_id=TASK,
                candidate_sha256=candidate,
                candidate_provenance=Provenance.PLATFORM,
                opponent_sha256=opponent,
                verdict=Verdict.PASSED,
                scorer_version=1,
                core_metric="mape",
                tolerance=0.05,
                candidate_core_metric=5.0,
                opponent_core_metric=None if opponent is None else 5.1,
                naive_core_metric=8.0,
                window_start=at - timedelta(days=14),
                window_end=at,
                report={},
                evaluated_at=at,
            )
        )
        .id
    )


def _served(
    models: ModelStore,
    sha256: str,
    basis_record_id: int,
    *,
    days_ago: float,
    provenance: Provenance = Provenance.PLATFORM,
) -> None:
    models.activations.append(
        Activation(
            task_id=TASK,
            model_sha256=sha256,
            provenance=provenance,
            basis=ActivationBasis.GATE,
            basis_record_id=basis_record_id,
            platform_commit=None,
            activated_at=NOW - timedelta(days=days_ago),
        )
    )


def _platform_model(
    models: ModelStore,
    engine: Engine,
    name: str,
    opponent: str | None,
    *,
    won_days_ago: float,
    served_days_ago: float | None,
) -> str:
    sha256 = _stored(models.root, name)
    verdict = _won(engine, sha256, opponent, days_ago=won_days_ago)
    if served_days_ago is not None:
        _served(models, sha256, verdict, days_ago=served_days_ago)
    return sha256


def _retention(models: ModelStore, engine: Engine, pinned: str | None) -> TaskRetention:
    return TaskRetention(
        TASK,
        models,
        GateVerdictStore(engine),
        ServingState(TASK, pinned_model=pinned, auto_train=True),
    )


def _clean(models: ModelStore, engine: Engine, *, pinned: str | None = None):
    return clean_platform_models(_retention(models, engine, pinned), now=NOW)


def _is_stored(models: ModelStore, sha256: str) -> bool:
    return model_directory(models.root, TASK, sha256).is_dir()


@pytest.mark.parametrize(
    ("stopped_days_ago", "removed"),
    [(29.99, False), (30, True), (45, True)],
    ids=["29-days-23-hours", "30-days", "45-days"],
)
def test_a_platform_model_is_removed_once_it_has_not_served_for_30_days(
    models: ModelStore, sqlite_engine: Engine, stopped_days_ago: float, removed: bool
) -> None:
    old = _platform_model(models, sqlite_engine, "old", None, won_days_ago=100, served_days_ago=99)
    current = _platform_model(
        models,
        sqlite_engine,
        "current",
        old,
        won_days_ago=stopped_days_ago + 1,
        served_days_ago=stopped_days_ago,
    )

    result = _clean(models, sqlite_engine)

    assert result.removed == ((old,) if removed else ())
    assert _is_stored(models, old) is not removed
    assert _is_stored(models, current)


def test_the_platform_model_standing_by_while_a_hand_off_is_pinned_is_kept(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """Spec example: however long it has not served, the current platform model stays."""
    platform = _platform_model(
        models, sqlite_engine, "platform", None, won_days_ago=100, served_days_ago=99
    )
    handoff = _stored(models.handoffs_root or Path(), "handoff")
    _served(models, handoff, 1, days_ago=90, provenance=Provenance.HANDOFF)

    result = _clean(models, sqlite_engine, pinned=handoff)

    assert result.removed == ()
    assert _is_stored(models, platform)
    assert model_directory(models.handoffs_root or Path(), TASK, handoff).is_dir()


def test_the_serving_model_and_the_pinned_model_are_kept(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """The pin waits for its rollback; the serving model was rolled back to long ago."""
    first = _platform_model(
        models, sqlite_engine, "first", None, won_days_ago=200, served_days_ago=199
    )
    pinned = _platform_model(
        models, sqlite_engine, "pinned", first, won_days_ago=150, served_days_ago=149
    )
    platform = _platform_model(
        models, sqlite_engine, "platform", pinned, won_days_ago=100, served_days_ago=99
    )
    models.activations.append(
        Activation(
            task_id=TASK,
            model_sha256=first,
            provenance=Provenance.PLATFORM,
            basis=ActivationBasis.ROLLBACK,
            basis_record_id=models.activations.history(TASK)[0].id,
            platform_commit=None,
            activated_at=NOW - timedelta(days=60),
        )
    )
    newer = _platform_model(
        models, sqlite_engine, "newer", first, won_days_ago=50, served_days_ago=None
    )

    result = _clean(models, sqlite_engine, pinned=pinned)

    assert result.removed == (platform,)
    assert {sha for sha in (first, pinned, newer) if _is_stored(models, sha)} == {
        first,
        pinned,
        newer,
    }


def test_a_platform_model_that_never_served_is_removed_once_replaced(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """Both won while a hand-off was pinned; the earlier one stood by and never served."""
    served = _platform_model(
        models, sqlite_engine, "served", None, won_days_ago=10, served_days_ago=9
    )
    _served(models, PINNED_HANDOFF, 1, days_ago=8, provenance=Provenance.HANDOFF)
    replaced = _platform_model(
        models, sqlite_engine, "replaced", served, won_days_ago=5, served_days_ago=None
    )
    standing_by = _platform_model(
        models, sqlite_engine, "standing_by", replaced, won_days_ago=1, served_days_ago=None
    )

    result = _clean(models, sqlite_engine, pinned=PINNED_HANDOFF)

    assert result.removed == (replaced,)
    assert _is_stored(models, served) and _is_stored(models, standing_by)


def test_cleanup_leaves_the_activations_untouched(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    old = _platform_model(models, sqlite_engine, "old", None, won_days_ago=100, served_days_ago=99)
    _platform_model(models, sqlite_engine, "current", old, won_days_ago=50, served_days_ago=49)
    before = models.activations.history(TASK)

    result = _clean(models, sqlite_engine)

    assert result.removed == (old,)
    assert models.activations.history(TASK) == before
    assert [recorded.model_sha256 for recorded in before][0] == old


def _replace(
    models: ModelStore, engine: Engine, replaced: str, *, pinned: str | None = None
) -> bool:
    return remove_replaced_platform_model(_retention(models, engine, pinned), replaced)


def test_a_replaced_platform_model_that_never_served_is_removed_at_once(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """Spec: a platform model that never served is removed when it is replaced."""
    _served(models, PINNED_HANDOFF, 1, days_ago=8, provenance=Provenance.HANDOFF)
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=None
    )
    winner = _platform_model(
        models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None
    )

    assert _replace(models, sqlite_engine, replaced, pinned=PINNED_HANDOFF)
    assert not _is_stored(models, replaced)
    assert _is_stored(models, winner)


def test_a_replaced_platform_model_that_served_waits_for_the_daily_cleanup(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=4
    )
    _platform_model(models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(models, sqlite_engine, replaced)
    assert _is_stored(models, replaced)


def test_a_replaced_platform_model_that_is_pinned_is_kept(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """The pin names it but the reconciler has not activated it yet: it never served."""
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=None
    )
    _platform_model(models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(models, sqlite_engine, replaced, pinned=replaced)
    assert _is_stored(models, replaced)


def test_a_model_that_is_still_the_platform_model_is_kept(
    models: ModelStore, sqlite_engine: Engine
) -> None:
    """The winner beat an earlier platform model, so the named one was not replaced."""
    earlier = _platform_model(
        models, sqlite_engine, "earlier", None, won_days_ago=10, served_days_ago=None
    )
    current = _platform_model(
        models, sqlite_engine, "current", earlier, won_days_ago=5, served_days_ago=None
    )

    assert not _replace(models, sqlite_engine, current)
    assert _is_stored(models, current)
