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

from shiro_mlops.data.activation_store import ActivationBasis, Provenance
from shiro_mlops.tasks.model_store import ModelStore, model_directory
from shiro_mlops.tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.tasks.retention import (
    TaskRetention,
    clean_platform_models,
    remove_replaced_platform_model,
)
from shiro_mlops.tasks.serving_state import ServingState
from tests.helpers import activation, record_verdict, store_named_model

TASK = "sample_task"
NOW = datetime(2026, 12, 1, 3, 0)
PINNED_HANDOFF = "0" * 64


@pytest.fixture
def versions(tmp_path: Path, sqlite_engine: Engine) -> ModelVersions:
    return open_model_versions(
        sqlite_engine,
        models_root=tmp_path / "models",
        handoffs_root=tmp_path / "handoffs",
        serving_dir=tmp_path / "serving",
    )


@pytest.fixture
def models(versions: ModelVersions) -> ModelStore:
    return versions.store


def _served(
    models: ModelStore,
    sha256: str,
    basis_record_id: int,
    *,
    days_ago: float,
    provenance: Provenance = Provenance.PLATFORM,
    basis: ActivationBasis = ActivationBasis.GATE,
) -> None:
    models.activations.append(
        activation(
            TASK,
            sha256,
            provenance=provenance,
            basis=basis,
            basis_record_id=basis_record_id,
            at=NOW - timedelta(days=days_ago),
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
    sha256 = store_named_model(models.root, TASK, name)
    won = record_verdict(engine, TASK, sha256, opponent, at=NOW - timedelta(days=won_days_ago))
    if served_days_ago is not None:
        _served(models, sha256, won.id, days_ago=served_days_ago)
    return sha256


def _retention(versions: ModelVersions, pinned: str | None) -> TaskRetention:
    return TaskRetention(TASK, versions, ServingState(TASK, pinned_model=pinned, auto_train=True))


def _clean(versions: ModelVersions, *, pinned: str | None = None):
    return clean_platform_models(_retention(versions, pinned), now=NOW)


def _is_stored(models: ModelStore, sha256: str) -> bool:
    return model_directory(models.root, TASK, sha256).is_dir()


@pytest.mark.parametrize(
    ("stopped_days_ago", "removed"),
    [(29.99, False), (30, True), (45, True)],
    ids=["29-days-23-hours", "30-days", "45-days"],
)
def test_a_platform_model_is_removed_once_it_has_not_served_for_30_days(
    versions: ModelVersions,
    models: ModelStore,
    sqlite_engine: Engine,
    stopped_days_ago: float,
    removed: bool,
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

    result = _clean(versions)

    assert result.removed == ((old,) if removed else ())
    assert _is_stored(models, old) is not removed
    assert _is_stored(models, current)


def test_the_platform_model_standing_by_while_a_hand_off_is_pinned_is_kept(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    """Spec example: however long it has not served, the current platform model stays."""
    platform = _platform_model(
        models, sqlite_engine, "platform", None, won_days_ago=100, served_days_ago=99
    )
    handoff = store_named_model(models.handoffs_root or Path(), TASK, "handoff")
    _served(models, handoff, 1, days_ago=90, provenance=Provenance.HANDOFF)

    result = _clean(versions, pinned=handoff)

    assert result.removed == ()
    assert _is_stored(models, platform)
    assert model_directory(models.handoffs_root or Path(), TASK, handoff).is_dir()


def test_the_serving_model_and_the_pinned_model_are_kept(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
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
    _served(
        models,
        first,
        models.activations.history(TASK)[0].id,
        days_ago=60,
        basis=ActivationBasis.ROLLBACK,
    )
    newer = _platform_model(
        models, sqlite_engine, "newer", first, won_days_ago=50, served_days_ago=None
    )

    result = _clean(versions, pinned=pinned)

    assert result.removed == (platform,)
    assert {sha for sha in (first, pinned, newer) if _is_stored(models, sha)} == {
        first,
        pinned,
        newer,
    }


def test_a_platform_model_that_never_served_is_removed_once_replaced(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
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

    result = _clean(versions, pinned=PINNED_HANDOFF)

    assert result.removed == (replaced,)
    assert _is_stored(models, served) and _is_stored(models, standing_by)


def test_cleanup_leaves_the_activations_untouched(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    old = _platform_model(models, sqlite_engine, "old", None, won_days_ago=100, served_days_ago=99)
    _platform_model(models, sqlite_engine, "current", old, won_days_ago=50, served_days_ago=49)
    before = models.activations.history(TASK)

    result = _clean(versions)

    assert result.removed == (old,)
    assert models.activations.history(TASK) == before
    assert [recorded.model_sha256 for recorded in before][0] == old


def _replace(versions: ModelVersions, replaced: str, *, pinned: str | None = None) -> bool:
    return remove_replaced_platform_model(_retention(versions, pinned), replaced)


def test_a_replaced_platform_model_that_never_served_is_removed_at_once(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    """Spec: a platform model that never served is removed when it is replaced."""
    _served(models, PINNED_HANDOFF, 1, days_ago=8, provenance=Provenance.HANDOFF)
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=None
    )
    winner = _platform_model(
        models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None
    )

    assert _replace(versions, replaced, pinned=PINNED_HANDOFF)
    assert not _is_stored(models, replaced)
    assert _is_stored(models, winner)


def test_a_replaced_platform_model_that_served_waits_for_the_daily_cleanup(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=4
    )
    _platform_model(models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(versions, replaced)
    assert _is_stored(models, replaced)


def test_a_replaced_platform_model_that_is_pinned_is_kept(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    """The pin names it but the reconciler has not activated it yet: it never served."""
    replaced = _platform_model(
        models, sqlite_engine, "replaced", None, won_days_ago=5, served_days_ago=None
    )
    _platform_model(models, sqlite_engine, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(versions, replaced, pinned=replaced)
    assert _is_stored(models, replaced)


def test_a_model_that_is_still_the_platform_model_is_kept(
    versions: ModelVersions, models: ModelStore, sqlite_engine: Engine
) -> None:
    """The winner beat an earlier platform model, so the named one was not replaced."""
    earlier = _platform_model(
        models, sqlite_engine, "earlier", None, won_days_ago=10, served_days_ago=None
    )
    current = _platform_model(
        models, sqlite_engine, "current", earlier, won_days_ago=5, served_days_ago=None
    )

    assert not _replace(versions, current)
    assert _is_stored(models, current)
