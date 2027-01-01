"""Monitoring (監控) of the model a task serves, and of the platform model standing by (ADR-0020 §2.9).

The report names what each evaluation is of, so the platform model's health is never
read as the serving model's:

- **Serving model**: the model the newest activation names, replayed on the gate's
  window ending at ``as_of`` (``ml_tasks.gate.evaluate_gate`` against the naive baseline,
  inputs known by each origin) and judged by the output contract's health rule with
  the task's ``[health]`` thresholds. A window that cannot support the core metric is
  inconclusive, not a warning.
- **Platform model while pinned**: evaluated against the serving model by the gate's
  platform win rule (non-inferior within ``[gate] tolerance``, ADR-0020 §2.3), the same
  rule that makes a training result the platform model, so the report shows whether it
  would pass the gate against the pin; its health never counts.
- **Freshness**: the serving model's training cutoff and its age at ``as_of``,
  whatever its provenance; a pinned platform model also says whether the standby
  platform model has changed since.
- **Track record**: where forecasts are issued, the serving model's core metric on
  the forecasts it issued (``issued_forecast.model_sha256``).

``WARNING`` comes from exactly four sources (``WarningSource``); a pin alone never warns,
nor does an unverified raw-response import, which the report only lists (ADR-0021 §2.5).
"""

from __future__ import annotations

import dataclasses
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

import pandas as pd

from shiro_mlops.contracts.output_contracts import (
    LOAD_CURVE,
    ORIGIN_COL,
    HealthAssessment,
    HealthStatus,
    get_output_contract,
)
from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL
from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.data.forecast_track_record import ForecastTrackRecordStore, TrackRecordWindow
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.hourly_actual_load import floor_to_hour
from shiro_mlops.data.model_load_store import LoadOutcome, ModelLoadStore
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.gate import (
    GATE_WINDOW,
    Contender,
    GateEvaluation,
    GateMatch,
    evaluate_gate,
)
from shiro_mlops.ml_tasks.model_versions import (
    LoadedServingModel,
    ModelLoadError,
    ModelVersions,
)
from shiro_mlops.ml_tasks.reconciler import ReconcileOutcome, ReconcileRejection
from shiro_mlops.ml_tasks.runner import TaskRuntime
from shiro_mlops.ml_tasks.serving_state import ServingState
from shiro_mlops.ml_tasks.task_model_versions import TaskModelVersions
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    SourceImportRecord,
    import_status_payload,
)

API_LOAD_TIMEOUT = timedelta(minutes=10)
"""How long after an activation the API may take to load it before monitoring warns.

The API polls every ``shiro_mlops.core.config.Settings.MODEL_POLL_INTERVAL_SECONDS``; the
margin over that interval covers an API restart and a large model's load.
"""
PLATFORM_NO_WIN_DAYS = 3
"""Calendar days without a platform training win, up to ``as_of``, that warn (``_days_without_win``)."""


class EvaluationTarget(StrEnum):
    """What one evaluation in the report is of."""

    SERVING = "serving"
    PLATFORM = "platform"


class WarningSource(StrEnum):
    """The only four reasons a monitoring report is ``WARNING``."""

    HEALTH = "health"
    NO_PLATFORM_WIN = "no_platform_win"
    DESIRED_NOT_IN_EFFECT = "desired_not_in_effect"
    NOT_LOADED = "not_loaded"


@dataclass(frozen=True)
class MonitoringWarning:
    source: WarningSource
    detail: str


@dataclass(frozen=True)
class PlatformRecords:
    """The records and stores monitoring reads; ``track_record`` only for the task that issues forecasts."""

    models: ModelVersions
    verdicts: GateVerdictStore
    loads: ModelLoadStore
    servability: ServabilityReportStore
    track_record: ForecastTrackRecordStore | None = None


@dataclass(frozen=True)
class ModelEvaluation:
    """One model replayed on the window; ``health`` is ``None`` when the core metric is inconclusive.

    ``beats_serving`` is set only for the platform model evaluated against the serving
    model: ``True`` when it would pass the gate against it by the platform win rule
    (non-inferior within the tolerance, not strictly better), ``None`` when inconclusive.
    """

    target: EvaluationTarget
    sha256: str
    provenance: Provenance
    training_cutoff: datetime
    core_metric: str
    core_metric_value: float | None
    metrics: Mapping[str, float]
    health: HealthAssessment | None
    window_start: datetime | None
    window_end: datetime | None
    origins: int
    beats_serving: bool | None = None


@dataclass(frozen=True)
class UnevaluatedModel:
    """A model the report should have evaluated but could not load: cleaned up, damaged or not servable."""

    target: EvaluationTarget
    sha256: str
    reason: str


@dataclass(frozen=True)
class ServingModel:
    """The serving model and how old it is.

    ``pinned_platform`` is a pinned model of platform provenance; only then are
    ``standby_platform_sha256`` and ``standby_platform_changed`` about the pin.
    """

    sha256: str
    provenance: Provenance
    activation_id: int
    activated_at: datetime
    training_cutoff: datetime
    training_cutoff_age: timedelta
    pinned: bool
    pinned_platform: bool
    standby_platform_sha256: str | None
    standby_platform_changed: bool | None


@dataclass(frozen=True)
class DesiredState:
    """The reconciler's plan for the desired state, as ``ModelVersions.plan`` decides it."""

    pinned_model: str | None
    outcome: ReconcileOutcome
    desired_sha256: str | None
    rejection: ReconcileRejection | None
    detail: str


@dataclass(frozen=True)
class ApiLoad:
    """Whether the API has loaded the newest activation, by the load records."""

    activation_id: int
    loaded: bool
    deadline: datetime
    latest_failure: str | None


@dataclass(frozen=True)
class TrackRecordScore:
    """The serving model's core metric on the forecasts it issued for target hours in the window."""

    sha256: str
    core_metric: str
    core_metric_value: float | None
    pairs: int
    window_start: datetime
    window_end: datetime


@dataclass(frozen=True)
class MonitoringReport:
    """What one monitoring run found.

    ``import_records`` are every source's import state as the run read the data, ``None`` where
    this stack does not import. ``import_outcome`` is how the monitoring's own import ended,
    ``None`` when it made none: unless it completed, states may be what earlier imports left.
    """

    task_id: str
    as_of: datetime
    status: HealthStatus
    warnings: tuple[MonitoringWarning, ...]
    serving: ServingModel | None
    evaluations: tuple[ModelEvaluation, ...]
    desired: DesiredState
    load: ApiLoad | None
    platform_days_without_win: int
    track_record: TrackRecordScore | None = None
    unevaluated: tuple[UnevaluatedModel, ...] = ()
    import_records: Mapping[str, SourceImportRecord] | None = None
    import_outcome: AttemptOutcome | None = None

    def to_payload(self) -> dict[str, Any]:
        """The JSON object the monitoring asset publishes; times are Taiwan-local ISO strings."""
        serving = self.serving
        return {
            "task_id": self.task_id,
            "as_of": self.as_of.isoformat(),
            "status": self.status.value,
            "warnings": [{"source": w.source.value, "detail": w.detail} for w in self.warnings],
            "serving": None
            if serving is None
            else {
                "sha256": serving.sha256,
                "provenance": serving.provenance.value,
                "activation_id": serving.activation_id,
                "activated_at": serving.activated_at.isoformat(),
                "training_cutoff": serving.training_cutoff.isoformat(),
                "training_cutoff_age_hours": serving.training_cutoff_age / timedelta(hours=1),
                "pinned": serving.pinned,
                "pinned_platform": serving.pinned_platform,
                "standby_platform_sha256": serving.standby_platform_sha256,
                "standby_platform_changed": serving.standby_platform_changed,
            },
            "evaluations": [_evaluation_payload(e) for e in self.evaluations],
            "unevaluated": [
                {"target": u.target.value, "sha256": u.sha256, "reason": u.reason}
                for u in self.unevaluated
            ],
            "desired": {
                "pinned_model": self.desired.pinned_model,
                "outcome": self.desired.outcome.value,
                "desired_sha256": self.desired.desired_sha256,
                "rejection": None
                if self.desired.rejection is None
                else self.desired.rejection.value,
                "detail": self.desired.detail,
            },
            "load": None
            if self.load is None
            else {
                "activation_id": self.load.activation_id,
                "loaded": self.load.loaded,
                "deadline": self.load.deadline.isoformat(),
                "latest_failure": self.load.latest_failure,
            },
            "platform_days_without_win": self.platform_days_without_win,
            "track_record": None
            if self.track_record is None
            else {
                "sha256": self.track_record.sha256,
                "core_metric": self.track_record.core_metric,
                "core_metric_value": self.track_record.core_metric_value,
                "pairs": self.track_record.pairs,
                "window_start": self.track_record.window_start.isoformat(),
                "window_end": self.track_record.window_end.isoformat(),
            },
            "import_outcome": None if self.import_outcome is None else self.import_outcome.value,
            "import_status": None
            if self.import_records is None
            else import_status_payload(self.import_records),
        }


def monitor_serving(
    task: TaskDefinition,
    runtime: TaskRuntime,
    desired: ServingState,
    records: PlatformRecords,
    *,
    as_of: datetime,
    import_records: Mapping[str, SourceImportRecord] | None = None,
    import_outcome: AttemptOutcome | None = None,
) -> MonitoringReport:
    """Report on the serving model, the platform model while pinned, and the four warning sources.

    Writes nothing. ``import_records`` and ``import_outcome`` go into the report as they are and
    decide nothing. A serving model that does not load raises (``ModelVersions``); a standby
    platform model that does not is listed as not evaluated. One gate-level evaluation replays
    the serving model; a pin whose platform model is another one adds a second.
    """
    report = dataclasses.replace(
        _record_report(task, desired, records, as_of),
        import_records=import_records,
        import_outcome=import_outcome,
    )
    versions = records.models.snapshot(task.task_id)
    if versions.serving is None:
        return report
    serving = records.models.load_serving(task, versions.serving)
    return _with_serving_model(
        report, serving, versions, _Replay(task, runtime, as_of), desired, records
    )


def _record_report(
    task: TaskDefinition, desired: ServingState, records: PlatformRecords, as_of: datetime
) -> MonitoringReport:
    """What the platform records say whatever model serves: the whole report before any activation."""
    planned = _planned(task, desired, records)
    days_without_win = _days_without_win(
        task.task_id, records.verdicts, records.servability, as_of=as_of
    )
    warnings = _record_warnings(planned, days_without_win)
    return MonitoringReport(
        task_id=task.task_id,
        as_of=as_of,
        status=_status(warnings),
        warnings=warnings,
        serving=None,
        evaluations=(),
        desired=planned,
        load=None,
        platform_days_without_win=days_without_win,
    )


@dataclass(frozen=True)
class _Replay:
    """The gate's window ending at ``as_of``, on which a task's models are replayed."""

    task: TaskDefinition
    runtime: TaskRuntime
    as_of: datetime

    def evaluate(
        self,
        target: EvaluationTarget,
        provenance: Provenance,
        model: Contender,
        *,
        against: Contender | None,
    ) -> ModelEvaluation:
        """Replay ``model`` against ``against`` (``None``: the naive baseline) by the gate."""
        match = GateMatch(self.task, model, against, provenance, as_of=self.as_of)
        evaluation = evaluate_gate(match, self.runtime)
        return _evaluation(self.task, target, provenance, model, evaluation)


def _with_serving_model(
    report: MonitoringReport,
    loaded: LoadedServingModel,
    versions: TaskModelVersions,
    replay: _Replay,
    desired: ServingState,
    records: PlatformRecords,
) -> MonitoringReport:
    """``report`` with the serving model of ``versions``: its load, replay, freshness and track record."""
    task_id, as_of, activation = replay.task.task_id, replay.as_of, loaded.activation
    api_load = _api_load(task_id, activation, records.loads)
    provenance = activation.activation.provenance
    serving = Contender(loaded.sha256, loaded.model)
    serving_evaluation = replay.evaluate(
        EvaluationTarget.SERVING, provenance, serving, against=None
    )
    platform_evaluations, unevaluated = _platform_evaluation(
        replay, desired, serving, versions, records.models
    )
    warnings = (
        *report.warnings,
        *_load_warnings(activation, api_load, as_of),
        *_health_warnings(serving_evaluation),
    )
    return dataclasses.replace(
        report,
        status=_status(warnings),
        warnings=warnings,
        serving=_serving_model(activation, serving, desired, versions.platform_sha256, as_of=as_of),
        evaluations=(serving_evaluation, *platform_evaluations),
        unevaluated=unevaluated,
        load=api_load,
        track_record=None
        if records.track_record is None
        else _track_record(
            task_id,
            replay.task.subject,
            activation.model_sha256,
            records.track_record,
            as_of,
        ),
    )


def _planned(task: TaskDefinition, desired: ServingState, records: PlatformRecords) -> DesiredState:
    plan = records.models.plan(task, desired)
    return DesiredState(
        pinned_model=desired.pinned_model,
        outcome=plan.outcome,
        desired_sha256=plan.desired_sha256,
        rejection=plan.rejection,
        detail=plan.detail,
    )


def _record_warnings(planned: DesiredState, days_without_win: int) -> tuple[MonitoringWarning, ...]:
    """The warnings the platform records raise whatever model serves."""
    warnings: list[MonitoringWarning] = []
    if planned.outcome is ReconcileOutcome.REJECTED:
        warnings.append(
            MonitoringWarning(
                WarningSource.DESIRED_NOT_IN_EFFECT, f"{planned.rejection}: {planned.detail}"
            )
        )
    if days_without_win >= PLATFORM_NO_WIN_DAYS:
        warnings.append(
            MonitoringWarning(
                WarningSource.NO_PLATFORM_WIN,
                f"platform training has not won on {days_without_win} days since its last win",
            )
        )
    return tuple(warnings)


def _load_warnings(
    activation: RecordedActivation, api_load: ApiLoad, as_of: datetime
) -> list[MonitoringWarning]:
    if api_load.loaded or as_of <= api_load.deadline:
        return []
    return [
        MonitoringWarning(
            WarningSource.NOT_LOADED,
            f"the API has not loaded activation {activation.id} ({activation.model_sha256}) "
            f"within {API_LOAD_TIMEOUT}; latest failure: "
            f"{api_load.latest_failure or 'no load attempt recorded'}",
        )
    ]


def _health_warnings(serving: ModelEvaluation) -> list[MonitoringWarning]:
    health = serving.health
    if health is None or health.status is not HealthStatus.WARNING:
        return []
    return [MonitoringWarning(WarningSource.HEALTH, health.reason)]


def _platform_evaluation(
    replay: _Replay,
    desired: ServingState,
    serving: Contender,
    versions: TaskModelVersions,
    models: ModelVersions,
) -> tuple[tuple[ModelEvaluation, ...], tuple[UnevaluatedModel, ...]]:
    """While pinned, the platform model against the serving one, or why it could not be loaded."""
    platform_sha256 = versions.platform_sha256
    if desired.pinned_model is None or platform_sha256 is None:
        return (), ()
    if platform_sha256 == serving.sha256:
        return (), ()
    try:
        loaded = models.load_platform(replay.task, versions)
    except ModelLoadError as error:
        return (), (UnevaluatedModel(EvaluationTarget.PLATFORM, platform_sha256, str(error)),)
    if loaded is None:
        raise RuntimeError(f"{platform_sha256} is the platform model but was not loaded")
    platform = Contender(loaded.sha256, loaded.model)
    evaluation = replay.evaluate(
        EvaluationTarget.PLATFORM, Provenance.PLATFORM, platform, against=serving
    )
    return (evaluation,), ()


def _serving_model(
    activation: RecordedActivation,
    serving: Contender,
    desired: ServingState,
    platform_sha256: str | None,
    *,
    as_of: datetime,
) -> ServingModel:
    provenance = activation.activation.provenance
    pinned = desired.pinned_model is not None and desired.pinned_model == activation.model_sha256
    pinned_platform = pinned and provenance is Provenance.PLATFORM
    cutoff = serving.model.declaration.training_cutoff
    return ServingModel(
        sha256=activation.model_sha256,
        provenance=provenance,
        activation_id=activation.id,
        activated_at=activation.activation.activated_at,
        training_cutoff=cutoff,
        training_cutoff_age=as_of - cutoff,
        pinned=pinned,
        pinned_platform=pinned_platform,
        standby_platform_sha256=platform_sha256 if pinned_platform else None,
        standby_platform_changed=(platform_sha256 != activation.model_sha256)
        if pinned_platform
        else None,
    )


def _status(warnings: Sequence[MonitoringWarning]) -> HealthStatus:
    return HealthStatus.WARNING if warnings else HealthStatus.HEALTHY


def _evaluation(
    task: TaskDefinition,
    target: EvaluationTarget,
    provenance: Provenance,
    contender: Contender,
    evaluation: GateEvaluation,
) -> ModelEvaluation:
    score = evaluation.candidate.score
    contract = get_output_contract(task.output_contract)
    health = (
        None
        if score.core_metric is None
        else contract.assess_health(
            task.health, {**score.metrics, contract.core_metric: score.core_metric}
        )
    )
    beats = None
    if target is EvaluationTarget.PLATFORM and evaluation.verdict is not Verdict.INCONCLUSIVE:
        beats = evaluation.verdict is Verdict.PASSED
    return ModelEvaluation(
        target=target,
        sha256=contender.sha256,
        provenance=provenance,
        training_cutoff=contender.model.declaration.training_cutoff,
        core_metric=contract.core_metric,
        core_metric_value=score.core_metric,
        metrics=dict(score.metrics),
        health=health,
        window_start=evaluation.window_start,
        window_end=evaluation.window_end,
        origins=evaluation.origins,
        beats_serving=beats,
    )


def _days_without_win(
    task_id: str,
    verdicts: GateVerdictStore,
    servability: ServabilityReportStore,
    *,
    as_of: datetime,
) -> int:
    """Calendar days without a platform training win, from the day after the last win to ``as_of``.

    Only records at or before ``as_of`` count. A result is a platform training verdict,
    or a failed servability check (such a result never reaches the gate, so it has no
    verdict). Every day in between counts whether or not training left a result that
    day: training that failed outright still left the platform model a day older.
    Never having won, the count starts on the day of the first result; without any
    result there is nothing to count. The day of ``as_of`` counts only once a result of
    that day is recorded: when that day's training should have finished cannot be told
    from its schedule, since a run can queue or take long.
    """
    platform = [
        recorded.verdict
        for recorded in verdicts.history(task_id)
        if recorded.verdict.candidate_provenance is Provenance.PLATFORM
        and recorded.verdict.evaluated_at <= as_of
    ]
    unservable = [
        recorded.check.checked_at
        for recorded in servability.history(task_id)
        if recorded.check.provenance is Provenance.PLATFORM
        and not recorded.check.servable
        and recorded.check.checked_at <= as_of
    ]
    results = [verdict.evaluated_at for verdict in platform] + unservable
    if not results:
        return 0
    wins = [verdict.evaluated_at for verdict in platform if verdict.verdict is Verdict.PASSED]
    first = max(wins).date() + timedelta(days=1) if wins else min(results).date()
    last = as_of.date()
    if all(at.date() < last for at in results):
        last -= timedelta(days=1)
    return max(0, (last - first).days + 1)


def _api_load(task_id: str, activation: RecordedActivation, loads: ModelLoadStore) -> ApiLoad:
    attempts = [r.load for r in loads.history(task_id) if r.load.activation_id == activation.id]
    failures = [a.reason for a in attempts if a.outcome is LoadOutcome.FAILED]
    return ApiLoad(
        activation_id=activation.id,
        loaded=any(a.outcome is LoadOutcome.LOADED for a in attempts),
        deadline=activation.activation.activated_at + API_LOAD_TIMEOUT,
        latest_failure=failures[-1] if failures else None,
    )


def _track_record(
    task_id: str,
    subject: str,
    sha256: str,
    store: ForecastTrackRecordStore,
    as_of: datetime,
) -> TrackRecordScore:
    """Issued forecasts are load curves, so the load curve contract scores them."""
    end = floor_to_hour(as_of)
    window = TrackRecordWindow(start=end - GATE_WINDOW, end=end)
    pairs = store.fetch_pairs(task_id, window, subject=subject, model_sha256=sha256)
    predictions = pd.DataFrame(
        {
            ORIGIN_COL: [floor_to_hour(pair.issued_at) for pair in pairs],
            DATETIME_COL: [pair.target_hour for pair in pairs],
            "predicted_load_mw": [pair.predicted_load_mw for pair in pairs],
        }
    )
    actual = pd.DataFrame(
        {
            DATETIME_COL: [pair.target_hour for pair in pairs],
            LOAD_MW_COL: [pair.actual_load_mw for pair in pairs],
        }
    ).drop_duplicates(DATETIME_COL)
    score = LOAD_CURVE.score(predictions, actual) if pairs else None
    return TrackRecordScore(
        sha256=sha256,
        core_metric=LOAD_CURVE.core_metric,
        core_metric_value=None if score is None else score.core_metric,
        pairs=len(pairs),
        window_start=window.start,
        window_end=window.end,
    )


def _evaluation_payload(evaluation: ModelEvaluation) -> dict[str, Any]:
    return {
        "target": evaluation.target.value,
        "sha256": evaluation.sha256,
        "provenance": evaluation.provenance.value,
        "training_cutoff": evaluation.training_cutoff.isoformat(),
        "core_metric": evaluation.core_metric,
        "core_metric_value": evaluation.core_metric_value,
        "health_status": None if evaluation.health is None else evaluation.health.status.value,
        "health_reason": "the window cannot support the core metric"
        if evaluation.health is None
        else evaluation.health.reason,
        "window_start": None
        if evaluation.window_start is None
        else evaluation.window_start.isoformat(),
        "window_end": None if evaluation.window_end is None else evaluation.window_end.isoformat(),
        "origins": evaluation.origins,
        "beats_serving": evaluation.beats_serving,
    }


def report_path(directory: Path, task_id: str) -> Path:
    """Where the latest monitoring report of a task is published: ``<directory>/<task_id>.json``."""
    return directory / f"{task_id}.json"


def publish_report(directory: Path, payload: Mapping[str, Any]) -> Path:
    """Replace the task's published report in one rename, so the API never reads half a file."""
    directory.mkdir(parents=True, exist_ok=True)
    path = report_path(directory, str(payload["task_id"]))
    # WHY-NOT(temporary): a fixed temporary name would collide when a manual monitoring run
    # overlaps the scheduled one; the slower rename would find the file already moved.
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), "utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def read_published_report(directory: Path, task_id: str) -> dict[str, Any] | None:
    """The task's latest published report; ``None`` before monitoring first ran."""
    path = report_path(directory, task_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError(f"{path} does not hold a monitoring report object")
    return payload
