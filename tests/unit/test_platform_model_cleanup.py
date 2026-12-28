"""Platform model retention (ADR-0020 §2.6): which stored platform models are removed.

The daily cleanup removes what retention no longer keeps; a gate winner's training run
removes the platform model it replaced at once when that one never served.

Expected values follow the ticket's acceptance criteria and the spec's example ("a
platform model standing by while pinned is not removed, however long it has not
served"). Records are written with explicit times; ``NOW`` is when the cleanup runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import ActivationBasis, ActivationStore, Provenance
from shiro_mlops.tasks.model_store import model_directory
from shiro_mlops.tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.tasks.serving_state import ServingState
from tests.helpers import record_activation, record_verdict, store_named_model

TASK = "sample_task"
NOW = datetime(2026, 12, 1, 3, 0)
PINNED_HANDOFF = "0" * 64


@dataclass(frozen=True)
class Host:
    """Where the test's models are stored and its records written."""

    models_root: Path
    handoffs_root: Path
    engine: Engine


@pytest.fixture
def versions(tmp_path: Path, sqlite_engine: Engine) -> ModelVersions:
    return open_model_versions(
        sqlite_engine,
        models_root=tmp_path / "models",
        handoffs_root=tmp_path / "handoffs",
        serving_dir=tmp_path / "serving",
    )


@pytest.fixture
def host(tmp_path: Path, sqlite_engine: Engine) -> Host:
    return Host(tmp_path / "models", tmp_path / "handoffs", sqlite_engine)


def _served(
    host: Host,
    sha256: str,
    basis_record_id: int,
    *,
    days_ago: float,
    provenance: Provenance = Provenance.PLATFORM,
    basis: ActivationBasis = ActivationBasis.GATE,
) -> None:
    record_activation(
        host.engine,
        TASK,
        sha256,
        provenance=provenance,
        basis=basis,
        basis_record_id=basis_record_id,
        at=NOW - timedelta(days=days_ago),
    )


def _platform_model(
    host: Host,
    name: str,
    opponent: str | None,
    *,
    won_days_ago: float,
    served_days_ago: float | None,
) -> str:
    sha256 = store_named_model(host.models_root, TASK, name)
    won = record_verdict(host.engine, TASK, sha256, opponent, at=NOW - timedelta(days=won_days_ago))
    if served_days_ago is not None:
        _served(host, sha256, won.id, days_ago=served_days_ago)
    return sha256


def _desired(pinned: str | None) -> ServingState:
    return ServingState(TASK, pinned_model=pinned, auto_train=True)


def _clean(versions: ModelVersions, *, pinned: str | None = None):
    return versions.clean_platform_models(TASK, _desired(pinned), now=NOW)


def _is_stored(host: Host, sha256: str) -> bool:
    return model_directory(host.models_root, TASK, sha256).is_dir()


@pytest.mark.parametrize(
    ("stopped_days_ago", "removed"),
    [(29.99, False), (30, True), (45, True)],
    ids=["29-days-23-hours", "30-days", "45-days"],
)
def test_a_platform_model_is_removed_once_it_has_not_served_for_30_days(
    versions: ModelVersions,
    host: Host,
    stopped_days_ago: float,
    removed: bool,
) -> None:
    old = _platform_model(host, "old", None, won_days_ago=100, served_days_ago=99)
    current = _platform_model(
        host,
        "current",
        old,
        won_days_ago=stopped_days_ago + 1,
        served_days_ago=stopped_days_ago,
    )

    result = _clean(versions)

    assert result.removed == ((old,) if removed else ())
    assert _is_stored(host, old) is not removed
    assert _is_stored(host, current)


def test_the_platform_model_standing_by_while_a_hand_off_is_pinned_is_kept(
    versions: ModelVersions, host: Host
) -> None:
    """Spec example: however long it has not served, the current platform model stays."""
    platform = _platform_model(host, "platform", None, won_days_ago=100, served_days_ago=99)
    handoff = store_named_model(host.handoffs_root, TASK, "handoff")
    _served(host, handoff, 1, days_ago=90, provenance=Provenance.HANDOFF)

    result = _clean(versions, pinned=handoff)

    assert result.removed == ()
    assert _is_stored(host, platform)
    assert model_directory(host.handoffs_root, TASK, handoff).is_dir()


def test_the_serving_model_and_the_pinned_model_are_kept(
    versions: ModelVersions, host: Host
) -> None:
    """The pin waits for its rollback; the serving model was rolled back to long ago."""
    first = _platform_model(host, "first", None, won_days_ago=200, served_days_ago=199)
    pinned = _platform_model(host, "pinned", first, won_days_ago=150, served_days_ago=149)
    platform = _platform_model(host, "platform", pinned, won_days_ago=100, served_days_ago=99)
    _served(
        host,
        first,
        ActivationStore(host.engine).history(TASK)[0].id,
        days_ago=60,
        basis=ActivationBasis.ROLLBACK,
    )
    newer = _platform_model(host, "newer", first, won_days_ago=50, served_days_ago=None)

    result = _clean(versions, pinned=pinned)

    assert result.removed == (platform,)
    assert {sha for sha in (first, pinned, newer) if _is_stored(host, sha)} == {
        first,
        pinned,
        newer,
    }


def test_a_platform_model_that_never_served_is_removed_once_replaced(
    versions: ModelVersions, host: Host
) -> None:
    """Both won while a hand-off was pinned; the earlier one stood by and never served."""
    served = _platform_model(host, "served", None, won_days_ago=10, served_days_ago=9)
    _served(host, PINNED_HANDOFF, 1, days_ago=8, provenance=Provenance.HANDOFF)
    replaced = _platform_model(host, "replaced", served, won_days_ago=5, served_days_ago=None)
    standing_by = _platform_model(
        host, "standing_by", replaced, won_days_ago=1, served_days_ago=None
    )

    result = _clean(versions, pinned=PINNED_HANDOFF)

    assert result.removed == (replaced,)
    assert _is_stored(host, served) and _is_stored(host, standing_by)


def test_cleanup_leaves_the_activations_untouched(versions: ModelVersions, host: Host) -> None:
    old = _platform_model(host, "old", None, won_days_ago=100, served_days_ago=99)
    _platform_model(host, "current", old, won_days_ago=50, served_days_ago=49)
    before = ActivationStore(host.engine).history(TASK)

    result = _clean(versions)

    assert result.removed == (old,)
    assert ActivationStore(host.engine).history(TASK) == before
    assert [recorded.model_sha256 for recorded in before][0] == old


def _replace(versions: ModelVersions, replaced: str, *, pinned: str | None = None) -> bool:
    return versions.remove_replaced_platform_model(TASK, replaced, _desired(pinned))


def test_a_replaced_platform_model_that_never_served_is_removed_at_once(
    versions: ModelVersions, host: Host
) -> None:
    """Spec: a platform model that never served is removed when it is replaced."""
    _served(host, PINNED_HANDOFF, 1, days_ago=8, provenance=Provenance.HANDOFF)
    replaced = _platform_model(host, "replaced", None, won_days_ago=5, served_days_ago=None)
    winner = _platform_model(host, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert _replace(versions, replaced, pinned=PINNED_HANDOFF)
    assert not _is_stored(host, replaced)
    assert _is_stored(host, winner)


def test_a_replaced_platform_model_that_served_waits_for_the_daily_cleanup(
    versions: ModelVersions, host: Host
) -> None:
    replaced = _platform_model(host, "replaced", None, won_days_ago=5, served_days_ago=4)
    _platform_model(host, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(versions, replaced)
    assert _is_stored(host, replaced)


def test_a_replaced_platform_model_that_is_pinned_is_kept(
    versions: ModelVersions, host: Host
) -> None:
    """The pin names it but the reconciler has not activated it yet: it never served."""
    replaced = _platform_model(host, "replaced", None, won_days_ago=5, served_days_ago=None)
    _platform_model(host, "winner", replaced, won_days_ago=0, served_days_ago=None)

    assert not _replace(versions, replaced, pinned=replaced)
    assert _is_stored(host, replaced)


def test_a_model_that_is_still_the_platform_model_is_kept(
    versions: ModelVersions, host: Host
) -> None:
    """The winner beat an earlier platform model, so the named one was not replaced."""
    earlier = _platform_model(host, "earlier", None, won_days_ago=10, served_days_ago=None)
    current = _platform_model(host, "current", earlier, won_days_ago=5, served_days_ago=None)

    assert not _replace(versions, current)
    assert _is_stored(host, current)
