"""The hand-off CLI against throwaway git repositories and data directories in tmp_path.

``HandoffHost`` is what ``python -m shiro_mlops.handoff`` runs on the host (ADR-0020
§2.1, §2.6): ``submit`` checks the declared source revision against the development
branch and the declared freeze against the host's data directory, ``status`` reports,
``delete`` and ``delete-freeze`` refuse anything still kept. Expected values come from
the ticket's acceptance criteria; packages are copies of the golden artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.contracts.declaration import DECLARATION_FILE
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.handoff_store import HandoffStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.freeze import FreezeManifest
from shiro_mlops.handoff import HandoffHost, HandoffRefusedError, main
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.model_store import model_directory, model_directory_sha256
from shiro_mlops.ml_tasks.model_versions import open_model_versions
from tests.helpers import handoff_provenance, record_activation, record_verdict

GOLDEN = Path(__file__).parents[1] / "fixtures" / "artifacts" / "recursive_regression" / "format_v1"
TASK = DYNAMIC_HORIZON_FORECAST
FROZEN_AT = "2026-09-21T00:00:00"
NOW = datetime(2026, 12, 2, 9, 0)
T0 = datetime(2026, 11, 1, 0, 0)


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+08:00"}
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    )
    return result.stdout.strip()


def _commit(repo: Path, path: str, content: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Host:
    """The remote's ``dev``, a researcher's clone pushing to it, and the host's main checkout."""

    researcher: Path
    checkout: Path
    data: Path
    engine: Engine

    def merged_revision(self) -> str:
        """A commit pushed to the remote's ``dev`` after the host last fetched."""
        commit = _commit(self.researcher, "lab/study.py", f"merged = {datetime.now()}\n")
        _git(self.researcher, "push", "-q", "origin", "HEAD:dev")
        return commit

    def unmerged_revision(self) -> str:
        """A commit pushed only to a branch that is not ``dev``."""
        commit = _commit(self.researcher, "lab/draft.py", f"draft = {datetime.now()}\n")
        _git(self.researcher, "push", "-q", "origin", "HEAD:study")
        _git(self.researcher, "reset", "-q", "--hard", "HEAD~1")
        return commit

    @property
    def freezes(self) -> Path:
        return self.data / "lab" / "freezes"

    def freeze(
        self,
        frozen_at: str = FROZEN_AT,
        content: bytes = b"frozen rows",
        unverified: Mapping[str, str] | None = None,
    ) -> str:
        """Write a freeze file and its manifest; return the file's SHA-256."""
        self.freezes.mkdir(parents=True, exist_ok=True)
        path = self.freezes / f"{frozen_at}.sqlite"
        path.write_bytes(content)
        sha256 = hashlib.sha256(content).hexdigest()
        manifest = FreezeManifest(
            frozen_at=datetime.fromisoformat(frozen_at),
            git_revision="0" * 40,
            schema_migrations=(),
            row_counts={},
            sha256=sha256,
            excluded_tables=(),
            excluded_columns={},
            unverified_sources=dict(unverified or {}),
        )
        path.with_suffix(".json").write_text(manifest.to_json(), encoding="utf-8")
        return sha256

    def package(
        self, source_revision: str, freeze_sha256: str, *, cutoff_hour: int = 1, name: str = "pkg"
    ) -> Path:
        """A hand-off package written by research, outside the host's stores."""
        directory = self.researcher.parent / "outbox" / name
        shutil.copytree(GOLDEN, directory)
        path = directory / DECLARATION_FILE
        declaration = json.loads(path.read_text(encoding="utf-8"))
        declaration["training_cutoff"] = f"2026-09-20T{cutoff_hour:02d}:00:00"
        declaration["provenance"] = handoff_provenance(
            freeze_sha256=freeze_sha256, frozen_at=FROZEN_AT, source_revision=source_revision
        )
        path.write_text(json.dumps(declaration), encoding="utf-8")
        return directory

    def desk(self, now: datetime = NOW) -> HandoffHost:
        models = open_model_versions(
            self.engine,
            models_root=self.data / "models",
            handoffs_root=self.data / "handoffs",
            serving_dir=self.checkout / "serving",
        )
        return HandoffHost(
            checkout=GitCheckout(self.checkout),
            freezes_dir=self.freezes,
            models=models,
            handoffs=HandoffStore(self.engine, clock=lambda: now),
            reports=ServabilityReportStore(self.engine, clock=lambda: now),
            verdicts=GateVerdictStore(self.engine),
            tasks=deployed_tasks(),
            clock=lambda: now,
        )


@pytest.fixture
def host(tmp_path: Path, sqlite_engine: Engine) -> Host:
    upstream = tmp_path / "upstream.git"
    researcher = tmp_path / "researcher"
    checkout = tmp_path / "checkout"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=dev", str(upstream))
    _git(tmp_path, "init", "-q", "--initial-branch=dev", str(researcher))
    _git(researcher, "config", "user.name", "Researcher")
    _git(researcher, "config", "user.email", "researcher@example.com")
    _git(researcher, "config", "commit.gpgsign", "false")
    _git(researcher, "remote", "add", "origin", str(upstream))
    _commit(researcher, "README", "repo\n")
    _git(researcher, "push", "-q", "origin", "dev")
    _git(tmp_path, "clone", "-q", "--branch", "dev", str(upstream), str(checkout))
    return Host(researcher, checkout, tmp_path / "data", sqlite_engine)


def _stored(host: Host, sha256: str) -> Path:
    return model_directory(host.data / "handoffs", TASK, sha256)


def test_a_submission_on_dev_is_copied_under_its_hash_and_recorded(host: Host) -> None:
    package = host.package(host.merged_revision(), host.freeze())

    submitted = host.desk().submit(package)

    assert submitted.directory == _stored(host, submitted.record.handoff.model_sha256)
    assert model_directory_sha256(submitted.directory) == model_directory_sha256(package)
    (recorded,) = HandoffStore(host.engine).history()
    assert recorded == submitted.record
    assert recorded.handoff.source_revision_on_dev is True
    assert recorded.handoff.submitted_at == NOW


def test_a_source_revision_not_on_dev_is_recorded_as_failing_the_ancestry_check(
    host: Host,
) -> None:
    package = host.package(host.unmerged_revision(), host.freeze())

    submitted = host.desk().submit(package)

    assert submitted.record.handoff.source_revision_on_dev is False
    assert submitted.directory.is_dir()


@pytest.mark.parametrize("freeze", ["missing", "altered"])
def test_a_missing_or_altered_freeze_is_refused_without_copying_or_recording(
    host: Host, freeze: str
) -> None:
    sha256 = host.freeze()
    if freeze == "missing":
        shutil.rmtree(host.freezes)
    else:
        (host.freezes / f"{FROZEN_AT}.sqlite").write_bytes(b"other rows")
    package = host.package(host.merged_revision(), sha256)

    with pytest.raises(HandoffRefusedError, match="freeze"):
        host.desk().submit(package)

    assert not (host.data / "handoffs").exists()
    assert HandoffStore(host.engine).history() == ()


def test_a_package_trained_on_an_unverified_freeze_is_refused_without_copying_or_recording(
    host: Host,
) -> None:
    unverified = {"cwa_observation": "unreachable", "cwa_forecast_f_d0047_091": "inconsistent"}
    package = host.package(host.merged_revision(), host.freeze(unverified=unverified))

    with pytest.raises(HandoffRefusedError) as refused:
        host.desk().submit(package)

    message = str(refused.value)
    assert f"{FROZEN_AT}.sqlite" in message
    for source_id, state in unverified.items():
        assert f"{source_id}: {state}" in message
    assert "freeze again" in message
    assert "train again" in message
    assert not (host.data / "handoffs").exists()
    assert HandoffStore(host.engine).history() == ()


def test_a_freeze_whose_manifest_predates_unverified_freezes_can_be_submitted(host: Host) -> None:
    package = host.package(host.merged_revision(), host.freeze())
    manifest = json.loads((host.freezes / f"{FROZEN_AT}.json").read_text(encoding="utf-8"))
    assert "unverified_sources" not in manifest

    host.desk().submit(package)

    assert len(HandoffStore(host.engine).history()) == 1


def _with_null_sources(manifest: Path) -> None:
    document = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps(document | {"unverified_sources": None}), encoding="utf-8")


@pytest.mark.parametrize(
    "spoil",
    [
        Path.unlink,
        lambda manifest: manifest.write_text("not json", encoding="utf-8"),
        lambda manifest: manifest.write_text("[]", encoding="utf-8"),
        lambda manifest: manifest.write_text("{}", encoding="utf-8"),
        _with_null_sources,
    ],
    ids=["missing", "not JSON", "a list", "no fields", "null sources"],
)
def test_a_freeze_without_a_readable_manifest_is_refused_because_it_may_be_unverified(
    host: Host, spoil: Callable[[Path], object]
) -> None:
    package = host.package(host.merged_revision(), host.freeze())
    spoil(host.freezes / f"{FROZEN_AT}.json")

    with pytest.raises(HandoffRefusedError, match=r"manifest .*whether .* verified"):
        host.desk().submit(package)

    assert not (host.data / "handoffs").exists()
    assert HandoffStore(host.engine).history() == ()


def test_a_directory_that_is_not_a_hand_off_package_is_refused(host: Host) -> None:
    with pytest.raises(HandoffRefusedError, match="hand-off"):
        host.desk().submit(GOLDEN)

    assert HandoffStore(host.engine).history() == ()


def test_submitting_the_same_bytes_again_keeps_one_copy_and_records_both(host: Host) -> None:
    package = host.package(host.merged_revision(), host.freeze())

    first = host.desk().submit(package)
    second = host.desk().submit(package)

    assert first.directory == second.directory
    assert len(HandoffStore(host.engine).history()) == 2


def test_submitting_a_served_package_again_restores_its_missing_directory(host: Host) -> None:
    """The remedy docs/how-to/recover-training-after-load-cold-start.md §7 gives for a hand-off."""
    package = host.package(host.merged_revision(), host.freeze())
    desk = host.desk()
    first = desk.submit(package)
    sha256 = first.directory.name
    _activate(host, sha256, Provenance.HANDOFF, hours=1)
    shutil.rmtree(first.directory)
    assert not desk.models.snapshot(TASK).serving_is_stored

    desk.submit(package)

    assert desk.models.snapshot(TASK).serving_is_stored
    assert model_directory_sha256(first.directory) == sha256


def _verdict(
    host: Host, candidate: str, verdict: Verdict, *, opponent: str | None, at: datetime
) -> int:
    return record_verdict(
        host.engine,
        TASK,
        candidate,
        opponent,
        verdict,
        provenance=Provenance.HANDOFF,
        at=at,
        candidate_core_metric=4.9,
        opponent_core_metric=5.1,
        window_start=T0,
        window_end=T0 + timedelta(days=14),
        report={
            "reason": "fixture",
            "origins": 336,
            "candidate": {"rejected_origins": []},
            "opponent": {
                "rejected_origins": [{"origin": "2026-11-03T05:15:00", "reason": "weather missing"}]
            },
        },
    ).id


def _servable(host: Host, sha256: str) -> None:
    ServabilityReportStore(host.engine, clock=lambda: NOW).record(
        TASK,
        sha256,
        provenance=Provenance.HANDOFF,
        stage="inference",
        violations=(),
        platform_commit=None,
    )


def _activate(host: Host, sha256: str, provenance: Provenance, *, hours: int) -> None:
    """Platform models as grandfathered; a hand-off on a pass against the naive baseline."""
    passed = None
    if provenance is Provenance.HANDOFF:
        passed = _verdict(host, sha256, Verdict.PASSED, opponent=None, at=T0)
    record_activation(
        host.engine,
        TASK,
        sha256,
        provenance=provenance,
        basis_record_id=passed,
        at=T0 + timedelta(hours=hours),
    )


def _platform_model(host: Host, cutoff_hour: int) -> str:
    staging = host.data / ".staging"
    shutil.copytree(GOLDEN, staging)
    path = staging / DECLARATION_FILE
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration["training_cutoff"] = f"2026-09-20T{cutoff_hour:02d}:00:00"
    path.write_text(json.dumps(declaration), encoding="utf-8")
    sha256 = model_directory_sha256(staging)
    target = model_directory(host.data / "models", TASK, sha256)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(target)
    return sha256


def _submitted(host: Host, cutoff_hour: int = 1) -> str:
    package = host.package(
        host.merged_revision(), host.freeze(), cutoff_hour=cutoff_hour, name=f"pkg{cutoff_hour}"
    )
    return host.desk().submit(package).record.handoff.model_sha256


def test_status_reports_an_inconclusive_package_with_the_days_it_has_been_pending(
    host: Host,
) -> None:
    serving = _platform_model(host, 0)
    _activate(host, serving, Provenance.PLATFORM, hours=0)
    sha256 = _submitted(host)
    _servable(host, sha256)
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=serving, at=NOW - timedelta(days=5))
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=serving, at=NOW - timedelta(days=1))

    status = host.desk().status(sha256)
    report = json.loads(status.to_json())

    assert report["pending_days"] == 5
    assert report["ever_activated"] is False
    assert report["servability"]["servable"] is True
    assert report["verdict"]["verdict"] == "inconclusive"
    assert report["verdict"]["opponent_sha256"] == serving
    assert report["verdict"]["scorer_version"] == 1
    assert report["verdict"]["candidate_core_metric"] == 4.9
    assert report["verdict"]["opponent_core_metric"] == 5.1
    assert report["verdict"]["naive_core_metric"] == 8.0
    assert report["verdict"]["window_start"] == T0.isoformat()
    assert report["verdict"]["opponent_rejected_origins"] == [
        {"origin": "2026-11-03T05:15:00", "reason": "weather missing"}
    ]
    assert "pending for 5 days" in status.to_text()


def test_status_counts_pending_days_from_the_newest_run_of_inconclusive_verdicts(
    host: Host,
) -> None:
    """A pass against A went stale and the pin was judged inconclusive against B twice:
    the package is pending again, since its first inconclusive verdict against B."""
    a = _platform_model(host, 0)
    b = _platform_model(host, 2)
    _activate(host, b, Provenance.PLATFORM, hours=0)
    sha256 = _submitted(host)
    _servable(host, sha256)
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=a, at=NOW - timedelta(days=9))
    _verdict(host, sha256, Verdict.PASSED, opponent=a, at=NOW - timedelta(days=6))
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=b, at=NOW - timedelta(days=3))
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=b, at=NOW - timedelta(days=1))

    pending = host.desk().status(sha256)
    _verdict(host, sha256, Verdict.PASSED, opponent=b, at=NOW)
    decided = host.desk().status(sha256)

    assert (pending.pending_days, pending.awaiting_verdict) == (3, True)
    assert (decided.pending_days, decided.awaiting_verdict) == (None, False)


def test_status_lists_as_rollback_targets_every_activated_sha_still_stored(host: Host) -> None:
    kept = _platform_model(host, 0)
    cleaned = _platform_model(host, 2)
    handoff = _submitted(host, 3)
    _activate(host, kept, Provenance.PLATFORM, hours=0)
    _activate(host, cleaned, Provenance.PLATFORM, hours=1)
    _activate(host, handoff, Provenance.HANDOFF, hours=2)
    shutil.rmtree(model_directory(host.data / "models", TASK, cleaned))
    _platform_model(host, 4)

    status = host.desk().status(handoff)

    assert status.rollback_sha256s == (kept, handoff)
    assert status.ever_activated is True
    assert status.serving_sha256 == handoff
    assert host.desk().serving(TASK) == handoff


def test_status_of_an_unknown_sha_is_refused(host: Host) -> None:
    with pytest.raises(HandoffRefusedError, match="no hand-off"):
        host.desk().status("0" * 64)


def test_a_package_that_never_served_and_failed_is_deleted_but_its_records_stay(
    host: Host,
) -> None:
    sha256 = _submitted(host)
    _servable(host, sha256)
    _verdict(host, sha256, Verdict.FAILED, opponent=None, at=NOW)

    deleted = host.desk().delete(sha256)

    assert deleted == _stored(host, sha256)
    assert not deleted.exists()
    assert len(HandoffStore(host.engine).for_model(sha256)) == 1
    assert len(GateVerdictStore(host.engine).for_candidate(TASK, sha256)) == 1


def _pending(host: Host, sha256: str) -> None:
    _servable(host, sha256)
    _verdict(host, sha256, Verdict.INCONCLUSIVE, opponent=None, at=NOW)


def _awaiting_first_evaluation(host: Host, sha256: str) -> None:
    del host, sha256


def _activated(host: Host, sha256: str) -> None:
    _servable(host, sha256)
    _activate(host, sha256, Provenance.HANDOFF, hours=1)


@pytest.mark.parametrize("state", [_pending, _awaiting_first_evaluation, _activated])
def test_a_package_that_served_or_awaits_a_verdict_is_not_deleted(host: Host, state: Any) -> None:
    sha256 = _submitted(host)
    state(host, sha256)

    with pytest.raises(HandoffRefusedError):
        host.desk().delete(sha256)

    assert _stored(host, sha256).is_dir()


def test_the_command_refuses_a_served_package_for_having_served_even_if_it_awaits_a_verdict(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Having served never changes, so waiting for the verdict would be the wrong advice."""
    sha256 = _submitted(host)
    _activated(host, sha256)
    _pending(host, sha256)
    monkeypatch.setattr("shiro_mlops.handoff.HandoffHost.on_host", lambda: host.desk())

    assert main(["delete", sha256]) == 1

    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == f"{sha256} served {TASK}; a package that served is kept for good\n"
    assert _stored(host, sha256).is_dir()


def test_a_freeze_a_kept_package_was_trained_on_is_not_deleted(host: Host) -> None:
    _submitted(host)

    with pytest.raises(HandoffRefusedError, match="kept"):
        host.desk().delete_freeze(host.freezes / f"{FROZEN_AT}.sqlite")

    assert (host.freezes / f"{FROZEN_AT}.sqlite").is_file()


def test_a_freeze_whose_packages_were_all_deleted_is_deleted_with_its_manifest(
    host: Host,
) -> None:
    sha256 = _submitted(host)
    _servable(host, sha256)
    _verdict(host, sha256, Verdict.FAILED, opponent=None, at=NOW)
    host.desk().delete(sha256)
    unused = host.freeze("2026-10-01T00:00:00", b"other rows")
    assert unused

    host.desk().delete_freeze(host.freezes / f"{FROZEN_AT}.sqlite")

    assert sorted(path.name for path in host.freezes.iterdir()) == [
        "2026-10-01T00:00:00.json",
        "2026-10-01T00:00:00.sqlite",
    ]


def test_the_command_prints_the_serving_sha_and_a_status_as_json(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    serving = _platform_model(host, 0)
    _activate(host, serving, Provenance.PLATFORM, hours=0)
    sha256 = _submitted(host)
    monkeypatch.setattr("shiro_mlops.handoff.HandoffHost.on_host", lambda: host.desk())

    assert main(["serving", TASK]) == 0
    assert capsys.readouterr().out.strip() == serving
    assert main(["status", sha256, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["model_sha256"] == sha256
    assert main(["delete", sha256]) == 1
    assert "awaits" in capsys.readouterr().err
