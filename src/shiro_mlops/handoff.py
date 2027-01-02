"""Hand-off CLI (交付, ADR-0020 §2.1, §2.6): submit, report on and delete hand-off packages on the host.

``python -m shiro_mlops.handoff <command>`` runs from the host's main checkout or one of
its linked worktrees; the stores are always the main checkout's ``DATA_DIR``:

- ``submit <dir>``: the declared freeze must be in ``DATA_DIR/lab/freezes/`` with the
  declared SHA-256, and the manifest beside it must be readable and name no unverified
  source (ADR-0021 §2.5), or nothing happens. After a fetch, whether the declared source
  revision is an ancestor of ``origin/dev`` is recorded; a package that fails it is
  still stored, and the servability check judges it. The package is copied into
  ``DATA_DIR/handoffs/<task_id>/<sha256>/``, hashed again, and a ``model_handoff`` row
  written. The check and the gate run later, in a run the ``handoff_evaluation``
  sensor launches.
- ``status <sha256> [--json]``: the servability violations, the verdict with its
  opponent and scorer version, both core metrics, the window, the naive baseline, both
  sides' rejected origins, days pending, whether it ever served, and the SHA-256s the
  task can roll back to.
- ``serving <task_id>``: the SHA-256 of the task's serving model.
- ``delete <sha256>``: only a package that never served and awaits no verdict; its
  records stay.
- ``delete-freeze <file>``: only a freeze no kept package was trained on.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from shiro_mlops.contracts.declaration import DECLARATION_FILE, Declaration, HandoffProvenance
from shiro_mlops.core.config import settings
from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, RecordedGateVerdict
from shiro_mlops.data.handoff_store import HandoffStore, RecordedHandoff
from shiro_mlops.data.servability_report_store import (
    RecordedServabilityCheck,
    ServabilityReportStore,
)
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.freeze import FREEZES_SUBDIR, manifest_path, read_freeze_manifest
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_tasks
from shiro_mlops.ml_tasks.handoff_evaluation import awaiting_verdict, pending_since
from shiro_mlops.ml_tasks.model_versions import (
    ModelVersions,
    ServedHandoffError,
    open_model_versions,
)

CLI_DESCRIPTION = (
    "Submit, report on and delete hand-off packages (ADR-0020) in the main checkout's "
    "DATA_DIR/handoffs/; the servability check and the gate run in Dagster."
)
DEV_REMOTE = "origin"
DEV_BRANCH = "dev"


class HandoffRefusedError(RuntimeError):
    """The command refused: nothing was copied, deleted or recorded."""


@dataclass(frozen=True)
class SubmittedHandoff:
    """Where the package was stored and the submission recorded."""

    directory: Path
    record: RecordedHandoff


@dataclass(frozen=True)
class HandoffStatus:
    """What ``status`` reports of one package; ``pending_days`` is set while it is inconclusive."""

    task_id: str
    model_sha256: str
    stored: bool
    submissions: tuple[RecordedHandoff, ...]
    servability: RecordedServabilityCheck | None
    verdict: RecordedGateVerdict | None
    pending_days: int | None
    awaiting_verdict: bool
    ever_activated: bool
    serving_sha256: str | None
    rollback_sha256s: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        latest = self.submissions[-1].handoff
        return {
            "task_id": self.task_id,
            "model_sha256": self.model_sha256,
            "stored": self.stored,
            "source_revision": latest.source_revision,
            "source_revision_on_dev": latest.source_revision_on_dev,
            "freeze_sha256": latest.freeze_sha256,
            "submitted_at": [s.handoff.submitted_at.isoformat() for s in self.submissions],
            "servability": None if self.servability is None else _servability(self.servability),
            "verdict": None if self.verdict is None else _verdict(self.verdict),
            "pending_days": self.pending_days,
            "awaiting_verdict": self.awaiting_verdict,
            "ever_activated": self.ever_activated,
            "serving_sha256": self.serving_sha256,
            "rollback_sha256s": list(self.rollback_sha256s),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def to_text(self) -> str:
        report = self.to_dict()
        lines = [
            f"Hand-off {self.model_sha256} for {self.task_id}",
            f"- source revision {report['source_revision']} "
            f"({'on' if report['source_revision_on_dev'] else 'NOT on'} {DEV_BRANCH}), "
            f"freeze {report['freeze_sha256']}",
            f"- submitted {len(self.submissions)} time(s), last at {report['submitted_at'][-1]}"
            + ("" if self.stored else "; deleted from the store"),
        ]
        lines += _servability_lines(report["servability"])
        lines += _verdict_lines(report["verdict"])
        if self.pending_days is not None:
            lines.append(f"- pending for {self.pending_days} days")
        elif self.awaiting_verdict:
            lines.append("- awaits a verdict")
        lines.append(f"- ever activated: {'yes' if self.ever_activated else 'no'}")
        lines.append(f"- serving now: {self.serving_sha256 or 'nothing'}")
        lines.append("- rollback targets: " + (", ".join(self.rollback_sha256s) or "none"))
        return "\n".join(lines)


@dataclass(frozen=True)
class HandoffHost:
    """The host's stores and checkout the commands act on."""

    checkout: GitCheckout
    freezes_dir: Path
    models: ModelVersions
    handoffs: HandoffStore
    reports: ServabilityReportStore
    verdicts: GateVerdictStore
    tasks: Mapping[str, TaskDefinition]
    clock: Callable[[], datetime] = taiwan_now

    @classmethod
    def on_host(cls) -> HandoffHost:
        """The main checkout of the working directory, its ``DATA_DIR`` and the TimescaleDB store."""
        checkout = GitCheckout(Path.cwd())
        main = checkout.main_checkout().directory
        engine = get_timescale_engine()
        ensure_timescale_hypertables(engine)
        return cls(
            checkout=checkout,
            freezes_dir=main / settings.DATA_DIR / FREEZES_SUBDIR,
            models=open_model_versions(
                engine,
                models_root=main / settings.models_dir,
                handoffs_root=main / settings.handoffs_dir,
                serving_dir=main / settings.serving_dir,
            ),
            handoffs=HandoffStore(engine),
            reports=ServabilityReportStore(engine),
            verdicts=GateVerdictStore(engine),
            tasks=deployed_tasks(),
        )

    def submit(self, directory: Path) -> SubmittedHandoff:
        """Check the freeze, record the ancestry check, store the package and record the submission."""
        declaration, provenance = self._handoff_declaration(directory)
        self._require_freeze(provenance)
        on_dev = self._on_dev(provenance.source_revision)
        saved = self.models.store_handoff(declaration.task_id, directory)
        record = self.handoffs.record(
            declaration.task_id,
            saved.sha256,
            source_revision=provenance.source_revision,
            freeze_sha256=provenance.freeze_sha256,
            source_revision_on_dev=on_dev,
        )
        return SubmittedHandoff(saved.directory, record)

    def status(self, sha256: str) -> HandoffStatus:
        """Report on a submitted package."""
        submissions = self._submissions(sha256)
        task_id = submissions[-1].handoff.task_id
        checks = self.reports.for_model(task_id, sha256)
        verdicts = self.verdicts.for_candidate(task_id, sha256)
        since = pending_since(verdicts)
        versions = self.models.snapshot(task_id)
        return HandoffStatus(
            task_id=task_id,
            model_sha256=sha256,
            stored=versions.is_stored(sha256, Provenance.HANDOFF),
            submissions=submissions,
            servability=checks[-1] if checks else None,
            verdict=verdicts[-1] if verdicts else None,
            pending_days=None if since is None else (self.clock() - since).days,
            awaiting_verdict=awaiting_verdict(submissions, checks, verdicts),
            ever_activated=versions.served(sha256),
            serving_sha256=versions.serving_sha256,
            rollback_sha256s=versions.rollback_sha256s,
        )

    def serving(self, task_id: str) -> str | None:
        """The SHA-256 the task's newest activation names; ``None`` before its first."""
        serving = self.models.serving_activation(task_id)
        return None if serving is None else serving.model_sha256

    def delete(self, sha256: str) -> Path:
        """Delete a package that never served and awaits no verdict; return where it was."""
        status = self.status(sha256)
        if status.awaiting_verdict and not status.ever_activated:
            raise HandoffRefusedError(
                f"{sha256} awaits a verdict for {status.task_id}; it is kept until it has one"
            )
        try:
            return self.models.delete_handoff(status.task_id, sha256)
        except ServedHandoffError as error:
            raise HandoffRefusedError(str(error)) from error

    def delete_freeze(self, freeze: Path) -> None:
        """Delete a freeze and its manifest unless a kept package was trained on it."""
        if not freeze.is_file():
            raise HandoffRefusedError(f"No freeze file at {freeze}")
        sha256 = _file_sha256(freeze)
        kept = sorted(
            {
                f"{s.handoff.task_id}/{s.handoff.model_sha256}"
                for s in self.handoffs.referencing_freeze(sha256)
                if self.models.handoff_is_stored(s.handoff.task_id, s.handoff.model_sha256)
            }
        )
        if kept:
            raise HandoffRefusedError(
                f"{freeze} is the freeze of kept hand-off packages: {', '.join(kept)}"
            )
        manifest_path(freeze).unlink(missing_ok=True)
        freeze.unlink()

    def _submissions(self, sha256: str) -> tuple[RecordedHandoff, ...]:
        submissions = self.handoffs.for_model(sha256)
        if not submissions:
            raise HandoffRefusedError(f"There is no hand-off {sha256}")
        return submissions

    def _handoff_declaration(self, directory: Path) -> tuple[Declaration, HandoffProvenance]:
        """The package's declaration and its hand-off provenance; refuses any other package."""
        path = directory / DECLARATION_FILE
        try:
            declaration = Declaration.from_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as error:
            raise HandoffRefusedError(
                f"{directory} holds no readable {DECLARATION_FILE}; write the hand-off with "
                f"write_handoff_artifact and pre-check it: {error}"
            ) from error
        provenance = declaration.provenance
        if not isinstance(provenance, HandoffProvenance):
            raise HandoffRefusedError(f"{directory} declares no hand-off provenance")
        if declaration.task_id not in self.tasks:
            raise HandoffRefusedError(
                f"{directory} declares task {declaration.task_id!r}, which is not deployed"
            )
        return declaration, provenance

    def _require_freeze(self, provenance: HandoffProvenance) -> None:
        freeze = self.freezes_dir / f"{provenance.frozen_at.isoformat()}.sqlite"
        if not freeze.is_file():
            raise HandoffRefusedError(
                f"The declared freeze {freeze} is not on the host; freeze on the host and "
                "train on that freeze"
            )
        actual = _file_sha256(freeze)
        if actual != provenance.freeze_sha256:
            raise HandoffRefusedError(
                f"The freeze {freeze} hashes to {actual}, not the declared "
                f"{provenance.freeze_sha256}"
            )
        self._require_verified(freeze)

    def _require_verified(self, freeze: Path) -> None:
        """Refuse a freeze whose manifest names an unverified source, or cannot say."""
        try:
            unverified = read_freeze_manifest(freeze).unverified_sources
        except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
            raise HandoffRefusedError(
                f"The manifest {manifest_path(freeze)} cannot be read, so whether the freeze was "
                f"verified is unknown: {type(error).__name__}: {error}"
            ) from error
        if unverified:
            sources = ", ".join(f"{source_id}: {state}" for source_id, state in unverified.items())
            raise HandoffRefusedError(
                f"The freeze {freeze} is unverified ({sources}); once the import has verified "
                "these sources, freeze again and train again on the new freeze"
            )

    def _on_dev(self, revision: str) -> bool:
        self.checkout.fetch(DEV_REMOTE, DEV_BRANCH)
        resolved = self.checkout.resolve(revision)
        return resolved is not None and self.checkout.is_ancestor(
            resolved, f"{DEV_REMOTE}/{DEV_BRANCH}"
        )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _servability(recorded: RecordedServabilityCheck) -> dict[str, Any]:
    check = recorded.check
    return {
        "servable": check.servable,
        "stage": check.stage,
        "violations": [dict(violation) for violation in check.violations],
        "checked_at": check.checked_at.isoformat(),
    }


def _verdict(recorded: RecordedGateVerdict) -> dict[str, Any]:
    verdict = recorded.verdict
    report = verdict.report

    def rejected(side: str) -> list[Any]:
        found = report.get(side)
        return list(found.get("rejected_origins", [])) if isinstance(found, dict) else []

    return {
        "id": recorded.id,
        "verdict": verdict.verdict.value,
        "reason": report.get("reason"),
        "opponent_sha256": verdict.opponent_sha256,
        "scorer_version": verdict.scorer_version,
        "core_metric": verdict.core_metric,
        "candidate_core_metric": verdict.candidate_core_metric,
        "opponent_core_metric": verdict.opponent_core_metric,
        "naive_core_metric": verdict.naive_core_metric,
        "window_start": None if verdict.window_start is None else verdict.window_start.isoformat(),
        "window_end": None if verdict.window_end is None else verdict.window_end.isoformat(),
        "candidate_rejected_origins": rejected("candidate"),
        "opponent_rejected_origins": rejected("opponent"),
        "evaluated_at": verdict.evaluated_at.isoformat(),
    }


def _servability_lines(servability: dict[str, Any] | None) -> list[str]:
    if servability is None:
        return ["- servability: not checked yet"]
    lines = [
        f"- servability: {'servable' if servability['servable'] else 'NOT servable'} "
        f"(stage {servability['stage']}, {servability['checked_at']})"
    ]
    lines += [
        f"  - {v['rule']} at {v['path'] or '<artifact>'}: {v['message']}"
        for v in servability["violations"]
    ]
    return lines


def _verdict_lines(verdict: dict[str, Any] | None) -> list[str]:
    if verdict is None:
        return ["- verdict: none yet"]
    return [
        f"- verdict {verdict['id']}: {verdict['verdict']} ({verdict['reason']}), "
        f"evaluated {verdict['evaluated_at']}",
        f"  - opponent {verdict['opponent_sha256'] or 'the naive baseline'}, "
        f"scorer version {verdict['scorer_version']}",
        f"  - {verdict['core_metric']}: candidate {verdict['candidate_core_metric']}, "
        f"opponent {verdict['opponent_core_metric']}, naive {verdict['naive_core_metric']}",
        f"  - window {verdict['window_start']} to {verdict['window_end']}",
        f"  - rejected origins: candidate {len(verdict['candidate_rejected_origins'])}, "
        f"opponent {len(verdict['opponent_rejected_origins'])}",
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("submit", help="submit a hand-off package").add_argument(
        "directory", type=Path
    )
    status = commands.add_parser("status", help="report on a submitted package")
    status.add_argument("sha256")
    status.add_argument("--json", action="store_true", help="print the report as JSON")
    commands.add_parser("serving", help="print a task's serving SHA-256").add_argument("task_id")
    commands.add_parser("delete", help="delete a package that never served").add_argument("sha256")
    commands.add_parser("delete-freeze", help="delete a freeze no kept package uses").add_argument(
        "freeze", type=Path
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command; a refusal prints its reason to stderr and exits 1."""
    args = _parser().parse_args(argv)
    host = HandoffHost.on_host()
    try:
        if args.command == "submit":
            submitted = host.submit(args.directory)
            print(submitted.directory)
            print(f"sha256 {submitted.record.handoff.model_sha256}")
            if not submitted.record.handoff.source_revision_on_dev:
                print(
                    f"source revision is not on {DEV_REMOTE}/{DEV_BRANCH}; "
                    "the servability check will refuse it"
                )
        elif args.command == "status":
            status = host.status(args.sha256)
            print(status.to_json() if args.json else status.to_text())
        elif args.command == "serving":
            print(host.serving(args.task_id) or "")
        elif args.command == "delete":
            print(host.delete(args.sha256))
        else:
            host.delete_freeze(args.freeze)
            print(args.freeze)
    except HandoffRefusedError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
