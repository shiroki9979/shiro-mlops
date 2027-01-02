"""Hand-off path of a research study (交付, ADR-0020 §2.1; docs/reference/lab.md §2.1).

A study trains on a data freeze and hands the model off as a package the host's
``python -m shiro_mlops.handoff submit`` accepts. Before submitting, the researcher can:

- ``precheck``: the platform's servability check, without the development-branch
  ancestry rule, which only the host can judge once the study is merged.
- ``preview_gate``: the platform's gate and scorer on the freeze, against an opponent
  the researcher names: a model the host stores (``stored_contender``, by the SHA-256
  ``handoff serving <task_id>`` prints), another package (``package_contender``), or
  the naive baseline. A preview is not a verdict; only the platform's gate counts.

Every artifact is written by ``write_handoff_artifact`` in ``src/``, never here.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from pathlib import Path

from shiro_mlops.core.config import settings
from shiro_mlops.core.constants import DATETIME_COL
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.hourly_actual_load import ONE_HOUR
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.freeze import open_freeze, read_freeze_manifest
from shiro_mlops.ml_tasks.artifact import (
    DeclaredModel,
    HandoffSource,
    read_artifact,
    write_handoff_artifact,
)
from shiro_mlops.ml_tasks.definition import TaskDefinition, require_training
from shiro_mlops.ml_tasks.gate import Contender, GateEvaluation, GateMatch, evaluate_gate
from shiro_mlops.ml_tasks.model_store import (
    ModelNotStoredError,
    load_model_with_sha256,
    model_directory,
    model_directory_sha256,
)
from shiro_mlops.ml_tasks.runner import fit_task, load_training_data
from shiro_mlops.ml_tasks.servability import ServabilityReport, check_servability


def train_handoff(
    task: TaskDefinition,
    freeze: Path,
    directory: Path,
    *,
    study_directory: str,
    hold_out_gate_window: bool = True,
    checkout: GitCheckout | None = None,
) -> DeclaredModel:
    """Train ``task``'s recipe on the freeze up to its ``frozen_at`` and write a hand-off into ``directory``.

    ``task`` carries the study's recipe (``[training]`` replaced with ``replace_training``
    or ``with_weather``). With ``hold_out_gate_window`` the last ``VALIDATION_WINDOW``
    (14 days) of load is held out of fitting, as platform training does, so the gate
    can judge the package as soon as it is submitted; without it the model fits every
    hour and the gate waits until 14 days of new load exist. ``study_directory`` is the
    study's ``lab/<YYYY-MM-DD>-<topic>``; ``checkout`` (default: the working directory)
    names the commit, and ``UncommittedChangesError`` is raised while it has
    uncommitted changes.
    """
    manifest = read_freeze_manifest(freeze)
    data = load_training_data(task, open_freeze(freeze), as_of=manifest.frozen_at)
    if not hold_out_gate_window:
        data = dataclasses.replace(data, validation_start=data.load[DATETIME_COL].max() + ONE_HOUR)
    return write_handoff_artifact(
        directory,
        fit_task(task, data).model,
        task=task,
        training_data=data,
        reference_points=require_training(task).weather.reference_points,
        source=HandoffSource(
            freeze_sha256=manifest.sha256,
            frozen_at=manifest.frozen_at,
            study_directory=study_directory,
        ),
        checkout=checkout or GitCheckout(Path.cwd()),
    )


def precheck(directory: Path, task: TaskDefinition) -> ServabilityReport:
    """The servability check of a package before submitting it; ancestry on ``dev`` is not judged."""
    return check_servability(directory, task)


def package_contender(directory: Path) -> Contender:
    """A package outside the host's stores, named by the SHA-256 of its directory."""
    return Contender(model_directory_sha256(directory), read_artifact(directory))


def host_model_roots() -> tuple[Path, Path]:
    """The host's platform model and hand-off stores, in the main checkout's ``DATA_DIR``."""
    main = GitCheckout(Path.cwd()).main_checkout().directory
    return main / settings.models_dir, main / settings.handoffs_dir


def stored_contender(
    task: TaskDefinition, sha256: str, *, roots: Sequence[Path] | None = None
) -> Contender:
    """The model the host stores under ``sha256``, read in place after its hash is verified.

    ``roots`` defaults to ``host_model_roots()``; the first root holding the SHA-256
    wins. Raises ``ModelNotStoredError`` when none does.
    """
    searched = host_model_roots() if roots is None else tuple(roots)
    for root in searched:
        if model_directory(root, task.task_id, sha256).is_dir():
            return Contender(sha256, load_model_with_sha256(root, task, sha256).model)
    raise ModelNotStoredError(
        f"No model {sha256} is stored for task {task.task_id!r} under "
        f"{', '.join(str(root) for root in searched)}"
    )


def preview_gate(
    task: TaskDefinition,
    candidate: Path,
    freeze: Path,
    *,
    opponent: Contender | None = None,
) -> GateEvaluation:
    """Judge the package in ``candidate`` as the platform judges a hand-off, on the freeze at ``frozen_at``.

    ``opponent`` ``None`` is the output contract's naive baseline. The result is the
    platform's ``GateEvaluation``; nothing is recorded.
    """
    match = GateMatch(
        task,
        package_contender(candidate),
        opponent,
        Provenance.HANDOFF,
        as_of=read_freeze_manifest(freeze).frozen_at,
    )
    return evaluate_gate(match, open_freeze(freeze))
