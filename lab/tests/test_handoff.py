"""Offline tests for lab.handoff (public seam: train_handoff, precheck, preview_gate over a freeze).

The source spans 24 days ending at ``LAST_HOUR`` and is frozen 13.5 days later, so the
gate window of a model holding out its last 14 days covers the last half day of
issue times with actual load.
"""

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from lab.backtest import recursive_regression_params
from lab.handoff import precheck as lab_precheck
from lab.handoff import preview_gate, stored_contender, train_handoff
from lab.tests.sources import LAST_HOUR, build_source, fast_backtest_task, runtime_over
from shiro_mlops.contracts.declaration import HandoffProvenance
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.freeze import freeze_data, read_freeze_manifest
from shiro_mlops.ml_tasks.artifact import UncommittedChangesError, read_artifact
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training
from shiro_mlops.ml_tasks.gate import Contender, GateMatch, evaluate_gate
from shiro_mlops.ml_tasks.model_store import (
    ModelNotStoredError,
    model_directory_sha256,
    store_directory,
)
from sqlalchemy import create_engine

FROZEN_AT = datetime(2026, 10, 4, 11, 0)
STUDY = "lab/2026-10-04-handoff-study"
SOURCE_HOURS = 24 * 24


@pytest.fixture(scope="module")
def task() -> TaskDefinition:
    return fast_backtest_task()


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("handoff") / "source.db"
    build_source(path, hours=SOURCE_HOURS)
    return path


@pytest.fixture(scope="module")
def freeze(source: Path) -> Path:
    return freeze_data(
        create_engine(f"sqlite:///{source}"),
        source.parent / "freezes",
        git_revision="0" * 40,
        clock=lambda: FROZEN_AT,
    )


def _git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=Lab", "-c", "user.email=lab@example.invalid", *args],
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> GitCheckout:
    repository = tmp_path_factory.mktemp("repository")
    _git(repository, "init", "-q")
    (repository / "study.py").write_text("print('study')\n", encoding="utf-8")
    _git(repository, "add", "study.py")
    _git(repository, "commit", "-q", "-m", "study")
    return GitCheckout(repository)


@pytest.fixture(scope="module")
def handoff(
    task: TaskDefinition,
    freeze: Path,
    checkout: GitCheckout,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    directory = tmp_path_factory.mktemp("outbox") / "candidate"
    train_handoff(task, freeze, directory, study_directory=STUDY, checkout=checkout)
    return directory


def test_a_trained_hand_off_passes_the_precheck_without_the_dev_ancestry_rule(
    task: TaskDefinition, handoff: Path
) -> None:
    report = lab_precheck(handoff, task)

    assert report.servable, report.to_text()


def test_the_research_provenance_names_the_freeze_the_commit_and_the_study(
    handoff: Path, freeze: Path, checkout: GitCheckout
) -> None:
    manifest = read_freeze_manifest(freeze)

    declaration = read_artifact(handoff).declaration

    assert declaration.provenance == HandoffProvenance(
        freeze_sha256=manifest.sha256,
        frozen_at=FROZEN_AT,
        source_revision=checkout.head(),
        study_directory=STUDY,
    )


def test_holding_out_the_gate_window_stops_training_fourteen_days_before_the_last_load_hour(
    handoff: Path,
) -> None:
    assert read_artifact(handoff).declaration.training_cutoff == LAST_HOUR - timedelta(days=14)


def test_training_on_everything_reaches_the_last_load_hour(
    task: TaskDefinition, freeze: Path, checkout: GitCheckout, tmp_path: Path
) -> None:
    declared = train_handoff(
        task,
        freeze,
        tmp_path / "everything",
        study_directory=STUDY,
        checkout=checkout,
        hold_out_gate_window=False,
    )

    assert declared.declaration.training_cutoff == LAST_HOUR


def test_a_hand_off_is_refused_while_the_worktree_has_uncommitted_changes(
    task: TaskDefinition, freeze: Path, tmp_path: Path
) -> None:
    repository = tmp_path / "dirty"
    repository.mkdir()
    _git(repository, "init", "-q")
    (repository / "study.py").write_text("print('draft')\n", encoding="utf-8")
    directory = tmp_path / "refused"

    with pytest.raises(UncommittedChangesError, match="study.py"):
        train_handoff(
            task, freeze, directory, study_directory=STUDY, checkout=GitCheckout(repository)
        )

    assert not directory.exists()


def test_the_preview_scores_the_same_core_metrics_as_the_platform_gate(
    task: TaskDefinition,
    source: Path,
    freeze: Path,
    checkout: GitCheckout,
    handoff: Path,
    tmp_path: Path,
) -> None:
    opponent_task = _fewer_trees(task)
    opponent_package = tmp_path / "opponent"
    train_handoff(opponent_task, freeze, opponent_package, study_directory=STUDY, checkout=checkout)
    store = tmp_path / "models"
    stored = store_directory(store, task.task_id, opponent_package)

    preview = preview_gate(
        task, handoff, freeze, opponent=stored_contender(task, stored.sha256, roots=[store])
    )
    match = GateMatch(
        task,
        Contender(model_directory_sha256(handoff), read_artifact(handoff)),
        Contender(stored.sha256, read_artifact(stored.directory)),
        Provenance.HANDOFF,
        as_of=FROZEN_AT,
    )
    platform = evaluate_gate(match, runtime_over(source))

    assert preview.candidate.score.core_metric is not None
    assert preview.opponent is not None and platform.opponent is not None
    assert preview.origins == platform.origins > 0
    assert preview.candidate.score.core_metric == platform.candidate.score.core_metric
    assert preview.opponent.score.core_metric == platform.opponent.score.core_metric
    assert preview.naive.core_metric == platform.naive.core_metric
    assert preview.verdict == platform.verdict


def test_the_preview_without_an_opponent_faces_the_naive_baseline(
    task: TaskDefinition, freeze: Path, handoff: Path
) -> None:
    preview = preview_gate(task, handoff, freeze)

    assert preview.opponent is None
    assert preview.naive.core_metric is not None


def test_an_opponent_stored_under_none_of_the_roots_is_refused(
    task: TaskDefinition, tmp_path: Path
) -> None:
    with pytest.raises(ModelNotStoredError, match="0{64}"):
        stored_contender(task, "0" * 64, roots=[tmp_path / "models", tmp_path / "handoffs"])


def _fewer_trees(task: TaskDefinition) -> TaskDefinition:
    params = recursive_regression_params(task)
    return replace_training(
        task,
        params=params.model_copy(
            update={"model": params.model.model_copy(update={"n_estimators": 5})}
        ),
    )
