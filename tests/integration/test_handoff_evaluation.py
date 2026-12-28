"""The hand-off evaluation sensor and its run (spec seam 3): submissions -> checks and verdicts.

One tick of the deployed ``handoff_evaluation`` sensor requests the runs that are due;
executing a requested run records a servability report and, where due, a gate verdict
(ADR-0020 §2.3 and its 2026-11-30 notes). Expected values come from the ticket's
acceptance criteria and the spec's examples. Where a verdict must come from a window
with enough data, the gate's scoring (``evaluate_gate``) is replaced by a stand-in
returning the verdict the example names; the rules about which verdict stands and
whom to evaluate against stay real.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dagster import DagsterInstance, Definitions, RunRequest, build_sensor_context
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import (
    Activation,
    ActivationBasis,
    ActivationStore,
    Provenance,
)
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.data.handoff_store import HandoffStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.pipelines import handoff_evaluation as pipeline
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.handoff_evaluation import platform_handoff_evaluator
from shiro_mlops.tasks import gate
from shiro_mlops.tasks.declaration import DECLARATION_FILE
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.tasks.gate import ContenderScore, GateEvaluation, GateMatch
from shiro_mlops.tasks.model_store import model_directory, model_directory_sha256
from shiro_mlops.tasks.model_versions import ModelNotServableError
from shiro_mlops.tasks.output_contracts import Score
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityRule
from shiro_mlops.tasks.serving_state import ServingStateError
from tests.helpers import record_activation, record_verdict, store_golden_artifact

GOLDEN = Path(__file__).parents[1] / "fixtures" / "artifacts" / "recursive_regression" / "format_v1"
TASK = DYNAMIC_HORIZON_FORECAST
TODAY = datetime(2026, 12, 2, 9, 0)
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A repo root whose ``serving/`` the test writes, a data directory, and a fixed clock."""
    deployed_tasks()
    (tmp_path / "repo" / "serving").mkdir(parents=True)
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    for task_id in deployed_tasks():
        _desire(task_id, pinned=None)
    monkeypatch.setattr(pipeline, "sensor_evaluation_time", lambda: TODAY)


def _desire(task_id: str, *, pinned: str | None) -> None:
    lines = [f'pinned_model = "{pinned}"'] if pinned else []
    lines.append("auto_train = true")
    (settings.serving_dir / f"{task_id}.toml").write_text("\n".join(lines) + "\n", "utf-8")


def _store(root: Path, cutoff_hour: int, provenance: dict[str, Any] | None = None) -> str:
    staging = root / ".staging"
    shutil.copytree(GOLDEN, staging)
    path = staging / DECLARATION_FILE
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration["training_cutoff"] = f"2026-09-20T{cutoff_hour:02d}:00:00"
    if provenance is not None:
        declaration["provenance"] = provenance
    path.write_text(json.dumps(declaration), encoding="utf-8")
    sha256 = model_directory_sha256(staging)
    target = model_directory(root, TASK, sha256)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(target)
    return sha256


def _submit(engine: Engine, cutoff_hour: int = 1, *, on_dev: bool = True, at=YESTERDAY) -> str:
    """A package as ``submit`` leaves it: stored under its hash, one submission recorded."""
    sha256 = _store(
        settings.handoffs_dir,
        cutoff_hour,
        {
            "origin": "handoff",
            "freeze_sha256": "f" * 64,
            "frozen_at": "2026-09-21T00:00:00",
            "source_revision": "a" * 40,
            "study_directory": "lab/2026-09-21-recipe-study",
        },
    )
    _resubmit(engine, sha256, on_dev=on_dev, at=at)
    return sha256


def _resubmit(engine: Engine, sha256: str, *, on_dev: bool = True, at=YESTERDAY) -> None:
    HandoffStore(engine, clock=lambda: at).record(
        TASK,
        sha256,
        source_revision="a" * 40,
        freeze_sha256="f" * 64,
        source_revision_on_dev=on_dev,
    )


def _serving_platform_model(engine: Engine, cutoff_hour: int) -> str:
    sha256 = _store(settings.models_dir, cutoff_hour)
    won = _verdict(engine, sha256, None, Verdict.PASSED, Provenance.PLATFORM, at=YESTERDAY)
    ActivationStore(engine).append(
        Activation(
            task_id=TASK,
            model_sha256=sha256,
            provenance=Provenance.PLATFORM,
            basis=ActivationBasis.GATE,
            basis_record_id=won,
            platform_commit=None,
            activated_at=YESTERDAY,
        )
    )
    return sha256


def _verdict(
    engine: Engine,
    candidate: str,
    opponent: str | None,
    verdict: Verdict,
    provenance: Provenance = Provenance.HANDOFF,
    *,
    at: datetime,
) -> int:
    return (
        GateVerdictStore(engine)
        .append(
            GateVerdict(
                task_id=TASK,
                candidate_sha256=candidate,
                candidate_provenance=provenance,
                opponent_sha256=opponent,
                verdict=verdict,
                scorer_version=1,
                core_metric="mape",
                tolerance=None if provenance is Provenance.HANDOFF else 0.05,
                candidate_core_metric=None,
                opponent_core_metric=None,
                naive_core_metric=None,
                window_start=None,
                window_end=None,
                report={"reason": "fixture"},
                evaluated_at=at,
            )
        )
        .id
    )


def _checked(engine: Engine, sha256: str, *, at: datetime = YESTERDAY) -> None:
    ServabilityReportStore(engine, clock=lambda: at).record(
        TASK,
        sha256,
        provenance=Provenance.HANDOFF,
        stage="inference",
        violations=(),
        platform_commit=None,
    )


def _tick(repository: TimeSeriesRepository) -> list[RunRequest]:
    with DagsterInstance.ephemeral() as instance:
        context = build_sensor_context(
            instance=instance, resources={"time_series_repo": repository}
        )
        result = defs.resolve_sensor_def(pipeline.HANDOFF_EVALUATION_SENSOR).evaluate_tick(context)
    return list(result.run_requests or [])


def _run(repository: TimeSeriesRepository, request: RunRequest) -> None:
    job = Definitions(
        jobs=[pipeline.handoff_evaluation_job], resources={"time_series_repo": repository}
    ).resolve_job_def(pipeline.HANDOFF_EVALUATION_JOB)
    result = job.execute_in_process(
        run_config=request.run_config, instance=DagsterInstance.ephemeral(), tags=request.tags
    )
    assert result.success


def _tick_and_run(repository: TimeSeriesRepository) -> list[RunRequest]:
    requests = _tick(repository)
    for request in requests:
        _run(repository, request)
    return requests


@dataclass
class ScoredStandIn:
    """Replaces the scoring behind the gate; records each opponent it was asked about."""

    verdict: Verdict
    opponents: list[str | None] = field(default_factory=list)

    def __call__(self, match: GateMatch, runtime: TaskRuntime) -> GateEvaluation:
        candidate, opponent = match.candidate, match.opponent
        self.opponents.append(None if opponent is None else opponent.sha256)

        def side(sha256: str, metric: float) -> ContenderScore:
            return ContenderScore(sha256, Score(metric), admitted_origins=336, rejected=())

        return GateEvaluation(
            verdict=self.verdict,
            reason="stand-in",
            provenance=match.provenance,
            core_metric="mape",
            scorer_version=1,
            tolerance=None,
            window_start=YESTERDAY - timedelta(days=14),
            window_end=YESTERDAY,
            origins=336,
            candidate=side(candidate.sha256, 4.9),
            opponent=None if opponent is None else side(opponent.sha256, 5.1),
            naive=Score(8.0),
        )


def _scored(monkeypatch: pytest.MonkeyPatch, verdict: Verdict) -> ScoredStandIn:
    stand_in = ScoredStandIn(verdict)
    monkeypatch.setattr(gate, "evaluate_gate", stand_in)
    return stand_in


def _verdicts(engine: Engine, sha256: str) -> list[tuple[Verdict, str | None]]:
    return [
        (recorded.verdict.verdict, recorded.verdict.opponent_sha256)
        for recorded in GateVerdictStore(engine).for_candidate(TASK, sha256)
    ]


def test_the_sensor_and_job_are_deployed() -> None:
    assert defs.resolve_sensor_def(pipeline.HANDOFF_EVALUATION_SENSOR)
    assert defs.resolve_job_def(pipeline.HANDOFF_EVALUATION_JOB)


def test_a_submission_is_checked_then_gated_against_the_serving_model_in_one_run(
    test_repo: TimeSeriesRepository,
) -> None:
    """No actual load is persisted, so the window holds no origin: inconclusive."""
    engine = test_repo.engine
    serving = _serving_platform_model(engine, 0)
    sha256 = _submit(engine)

    (request,) = _tick_and_run(test_repo)

    (check,) = ServabilityReportStore(engine).for_model(TASK, sha256)
    assert (check.check.servable, check.check.provenance) == (True, Provenance.HANDOFF)
    assert _verdicts(engine, sha256) == [(Verdict.INCONCLUSIVE, serving)]
    assert request.tags[pipeline.HANDOFF_REASON_TAG] == "submitted"
    assert _tick(test_repo) == []


def test_an_invalid_desired_state_fails_the_tick_though_a_submission_is_due(
    test_repo: TimeSeriesRepository,
) -> None:
    _submit(test_repo.engine)
    (settings.serving_dir / f"{TASK}.toml").write_text("auto_train = 1\n", encoding="utf-8")

    with pytest.raises(ServingStateError, match=f"serving/{TASK}.toml"):
        _tick(test_repo)


def test_a_source_revision_not_on_dev_is_not_servable_and_never_gated(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    sha256 = _submit(engine, on_dev=False)

    _tick_and_run(test_repo)

    (check,) = ServabilityReportStore(engine).for_model(TASK, sha256)
    assert check.check.servable is False
    assert [v["rule"] for v in check.check.violations] == [
        ServabilityRule.SOURCE_REVISION_NOT_ON_DEV.value
    ]
    assert _verdicts(engine, sha256) == []
    assert _tick(test_repo) == []


def test_the_same_bytes_submitted_again_are_checked_again_but_keep_their_verdict(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = test_repo.engine
    sha256 = _submit(engine, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, None, Verdict.FAILED, at=YESTERDAY - timedelta(days=3))
    _resubmit(engine, sha256, at=YESTERDAY)
    scored = _scored(monkeypatch, Verdict.PASSED)

    _tick_and_run(test_repo)

    assert len(ServabilityReportStore(engine).for_model(TASK, sha256)) == 2
    assert _verdicts(engine, sha256) == [(Verdict.FAILED, None)]
    assert scored.opponents == []


def test_an_inconclusive_verdict_is_evaluated_once_a_day_against_the_model_serving_then(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submitted while A served; when the data suffice B serves, so it is judged against B."""
    engine = test_repo.engine
    a = _serving_platform_model(engine, 0)
    sha256 = _submit(engine, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, a, Verdict.INCONCLUSIVE, at=YESTERDAY - timedelta(days=3))
    b = _serving_platform_model(engine, 2)
    scored = _scored(monkeypatch, Verdict.FAILED)

    (request,) = _tick_and_run(test_repo)

    assert request.tags[pipeline.HANDOFF_REASON_TAG] == "inconclusive"
    assert scored.opponents == [b]
    assert _verdicts(engine, sha256)[-1] == (Verdict.FAILED, b)
    monkeypatch.setattr(pipeline, "sensor_evaluation_time", lambda: TODAY + timedelta(days=1))
    assert _tick(test_repo) == []


def test_an_inconclusive_verdict_reached_today_waits_for_tomorrow(
    test_repo: TimeSeriesRepository,
) -> None:
    engine = test_repo.engine
    sha256 = _submit(engine)
    _checked(engine, sha256)
    _verdict(engine, sha256, None, Verdict.INCONCLUSIVE, at=TODAY - timedelta(hours=1))

    assert _tick(test_repo) == []


def test_a_failed_verdict_is_never_evaluated_again(test_repo: TimeSeriesRepository) -> None:
    engine = test_repo.engine
    sha256 = _submit(engine, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, None, Verdict.INCONCLUSIVE, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, None, Verdict.FAILED, at=YESTERDAY)

    assert _tick(test_repo) == []


def test_a_package_the_platform_can_no_longer_serve_fails_its_reevaluation(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It was servable when checked. A re-evaluation records no new check, but loading still checks."""
    engine = test_repo.engine
    sha256 = store_golden_artifact(settings.handoffs_dir, TASK, max_horizon_hours=24)
    _resubmit(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, None, Verdict.INCONCLUSIVE, at=YESTERDAY - timedelta(days=3))
    scored = _scored(monkeypatch, Verdict.PASSED)

    with pytest.raises(ModelNotServableError, match=f"{sha256}(?s:.)*servability-horizon"):
        _tick_and_run(test_repo)

    assert scored.opponents == []
    assert _verdicts(engine, sha256) == [(Verdict.INCONCLUSIVE, None)]
    assert len(ServabilityReportStore(engine).for_model(TASK, sha256)) == 1


def test_a_serving_model_the_platform_can_no_longer_serve_fails_the_evaluation_against_it(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The package's own check is recorded; no verdict is reached against an opponent not loaded."""
    engine = test_repo.engine
    serving = store_golden_artifact(settings.models_dir, TASK, max_horizon_hours=24)
    won = record_verdict(engine, TASK, serving, at=YESTERDAY)
    record_activation(engine, TASK, serving, basis_record_id=won.id, at=YESTERDAY)
    sha256 = _submit(engine)
    scored = _scored(monkeypatch, Verdict.PASSED)

    with pytest.raises(ModelNotServableError, match=f"{serving}(?s:.)*servability-horizon"):
        _tick_and_run(test_repo)

    assert scored.opponents == []
    (check,) = ServabilityReportStore(engine).for_model(TASK, sha256)
    assert check.check.servable
    assert _verdicts(engine, sha256) == []


def _passed_against_a_then_b_serves(engine: Engine) -> tuple[str, str]:
    a = _serving_platform_model(engine, 0)
    sha256 = _submit(engine, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, a, Verdict.PASSED, at=YESTERDAY - timedelta(days=3))
    b = _serving_platform_model(engine, 2)
    return sha256, b


def test_a_pinned_package_whose_pass_is_stale_is_evaluated_once_against_the_serving_model(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = test_repo.engine
    sha256, b = _passed_against_a_then_b_serves(engine)
    _desire(TASK, pinned=sha256)
    scored = _scored(monkeypatch, Verdict.PASSED)

    (request,) = _tick_and_run(test_repo)

    assert request.tags[pipeline.HANDOFF_REASON_TAG] == "stale_pin"
    assert scored.opponents == [b]
    assert _verdicts(engine, sha256)[-1] == (Verdict.PASSED, b)
    assert _tick(test_repo) == []


def _launch_new(repository: TimeSeriesRepository, launched: set[str]) -> list[RunRequest]:
    """One tick as Dagster runs it: a run key already launched is skipped, the rest run."""
    requests = [request for request in _tick(repository) if request.run_key not in launched]
    for request in requests:
        assert request.run_key is not None
        launched.add(request.run_key)
        _run(repository, request)
    return requests


def _on(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    """Ticks at ``at``, and the verdicts its runs record are stamped ``at``."""
    monkeypatch.setattr(pipeline, "sensor_evaluation_time", lambda: at)
    monkeypatch.setattr(
        pipeline,
        "platform_handoff_evaluator",
        lambda engine: platform_handoff_evaluator(engine, clock=lambda: at),
    )


def test_a_stale_pin_judged_inconclusive_is_evaluated_again_the_next_day_once(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: ``inconclusive`` is evaluated again daily against the model serving then."""
    engine = test_repo.engine
    sha256, b = _passed_against_a_then_b_serves(engine)
    _desire(TASK, pinned=sha256)
    scored = _scored(monkeypatch, Verdict.INCONCLUSIVE)
    launched: set[str] = set()

    _on(monkeypatch, TODAY)
    first_day = _launch_new(test_repo, launched)
    _on(monkeypatch, TODAY + timedelta(hours=6))
    later_that_day = _launch_new(test_repo, launched)
    _on(monkeypatch, TODAY + timedelta(days=1))
    scored.verdict = Verdict.PASSED
    next_day = _launch_new(test_repo, launched)

    assert [len(first_day), len(later_that_day), len(next_day)] == [1, 0, 1]
    assert scored.opponents == [b, b]
    assert _verdicts(engine, sha256)[-1] == (Verdict.PASSED, b)


def test_a_package_is_evaluated_at_most_once_a_day_even_when_the_serving_model_changes(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale pin judged inconclusive against B; C serves later that day. The next
    evaluation is the next day's, against C, though both reasons are due then."""
    engine = test_repo.engine
    sha256, b = _passed_against_a_then_b_serves(engine)
    _desire(TASK, pinned=sha256)
    scored = _scored(monkeypatch, Verdict.INCONCLUSIVE)
    launched: set[str] = set()

    _on(monkeypatch, TODAY)
    first_day = _launch_new(test_repo, launched)
    c = _serving_platform_model(engine, 3)
    _on(monkeypatch, TODAY + timedelta(hours=6))
    later_that_day = _launch_new(test_repo, launched)
    _on(monkeypatch, TODAY + timedelta(days=1))
    next_day = _launch_new(test_repo, launched)

    assert [len(first_day), len(later_that_day), len(next_day)] == [1, 0, 1]
    assert scored.opponents == [b, c]


def test_a_package_whose_newest_verdict_is_inconclusive_is_evaluated_daily_though_it_once_passed(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec #456: ``inconclusive`` is evaluated again daily, after a pass that went stale too."""
    engine = test_repo.engine
    sha256, b = _passed_against_a_then_b_serves(engine)
    _verdict(engine, sha256, b, Verdict.INCONCLUSIVE, at=YESTERDAY)
    scored = _scored(monkeypatch, Verdict.PASSED)

    (request,) = _tick_and_run(test_repo)

    assert request.tags[pipeline.HANDOFF_REASON_TAG] == "inconclusive"
    assert scored.opponents == [b]
    assert _verdicts(engine, sha256)[-1] == (Verdict.PASSED, b)
    assert _tick(test_repo) == []


def test_a_stale_pass_that_is_not_pinned_is_not_evaluated_again(
    test_repo: TimeSeriesRepository,
) -> None:
    _passed_against_a_then_b_serves(test_repo.engine)

    assert _tick(test_repo) == []


def test_a_pass_reached_today_that_goes_stale_is_evaluated_again_the_same_day_once(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec #482: a pinned stale pass is evaluated once against the serving model; only
    ``inconclusive`` waits a day. Pending against A, the package passes in the morning's
    daily evaluation; B replaces A and the package is pinned before the day is over."""
    engine = test_repo.engine
    a = _serving_platform_model(engine, 0)
    sha256 = _submit(engine, at=YESTERDAY - timedelta(days=3))
    _checked(engine, sha256, at=YESTERDAY - timedelta(days=3))
    _verdict(engine, sha256, a, Verdict.INCONCLUSIVE, at=YESTERDAY)
    scored = _scored(monkeypatch, Verdict.PASSED)
    launched: set[str] = set()

    _on(monkeypatch, TODAY)
    morning = _launch_new(test_repo, launched)
    b = _serving_platform_model(engine, 2)
    _desire(TASK, pinned=sha256)
    _on(monkeypatch, TODAY + timedelta(hours=6))
    after_the_pin = _launch_new(test_repo, launched)
    _on(monkeypatch, TODAY + timedelta(hours=7))
    an_hour_later = _launch_new(test_repo, launched)

    assert [len(morning), len(after_the_pin), len(an_hour_later)] == [1, 1, 0]
    assert after_the_pin[0].tags[pipeline.HANDOFF_REASON_TAG] == "stale_pin"
    assert scored.opponents == [a, b]
    assert _verdicts(engine, sha256)[-1] == (Verdict.PASSED, b)
    assert _tick(test_repo) == []
