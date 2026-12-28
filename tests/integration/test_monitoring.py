"""Monitoring of the serving model (spec seam 1): reports built from persisted data and platform records.

Expected values come from #484 and ADR-0020 §2.9. As in the gate tests, the model
doubles predict the persisted actual load scaled by a known factor, so their MAPE on
any window is that factor's error exactly; the dynamic horizon forecast warns from
``max_mape = 10``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import Provenance, RecordedActivation
from shiro_mlops.data.forecast_track_record import ForecastTrackRecordStore
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.model_load_store import LoadOutcome, ModelLoad, ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityCheck, ServabilityReportStore
from shiro_mlops.tasks.artifact import DeclaredModel
from shiro_mlops.tasks.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.model_store import LoadedModel, ModelNotStoredError
from shiro_mlops.tasks.model_versions import (
    LoadedServingModel,
    ModelNotServableError,
    ModelVersions,
    TaskModelVersions,
    open_model_versions,
)
from shiro_mlops.tasks.monitoring import (
    API_LOAD_TIMEOUT,
    EvaluationTarget,
    MonitoringReport,
    PlatformRecords,
    WarningSource,
    monitor_serving,
)
from shiro_mlops.tasks.output_contracts import HealthStatus
from shiro_mlops.tasks.reconciler import Reconciliation
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.servability import ServabilityRule
from shiro_mlops.tasks.serving_state import ServingState
from shiro_mlops.tasks.types.base import PredictionData
from tests.helpers import (
    canonical_observation_batch,
    gate_verdict,
    record_activation,
    store_golden_artifact,
    task_runtime,
    write_derived_load,
)

ARTIFACTS = Path(__file__).parents[1] / "fixtures" / "artifacts"
LAST_HOUR = datetime(2026, 11, 30, 23, 0)
AS_OF = LAST_HOUR + timedelta(minutes=30)
HOURS = 24 * 40
CUTOFF = AS_OF - timedelta(days=15)
PLATFORM, HANDOFF, OTHER = "a" * 64, "b" * 64, "c" * 64
TASK = deployed_task(DYNAMIC_HORIZON_FORECAST)


def _trending_load() -> tuple[pd.DataFrame, pd.DataFrame]:
    times = pd.date_range(end=LAST_HOUR, periods=HOURS, freq="h")
    daily = np.sin(2 * np.pi * times.hour / 24.0)
    load = pd.DataFrame(
        {"datetime": times, "load_mw": 30000.0 + 3000.0 * daily + 20.0 * np.arange(HOURS)}
    )
    weather = pd.DataFrame(
        {"datetime": times, "temperature": 28.0 + 4.0 * daily, "relative_humidity": 75.0}
    )
    return load, weather


@dataclass(frozen=True)
class _ScaledActual:
    """Predicts the persisted actual load of each weather hour times ``factor``."""

    actual: pd.Series
    factor: float

    def predict(self, data: PredictionData) -> pd.DataFrame:
        hours = pd.DatetimeIndex(pd.to_datetime(data.weather["datetime"]))
        return pd.DataFrame(
            {
                "datetime": hours,
                "predicted_load_mw": self.actual.reindex(hours).to_numpy() * self.factor,
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("monitoring never saves a model")


@pytest.fixture
def actual(test_repo: TimeSeriesRepository) -> pd.DataFrame:
    load, weather = _trending_load()
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return load


@pytest.fixture
def runtime(test_repo: TimeSeriesRepository, actual: pd.DataFrame) -> TaskRuntime:
    return task_runtime(test_repo)


@dataclass(frozen=True, kw_only=True)
class _HostRecords(PlatformRecords):
    """The records monitoring reads, and the engine the tests write them to."""

    engine: Engine


@pytest.fixture
def records(test_repo: TimeSeriesRepository, tmp_path: Path) -> _HostRecords:
    engine = test_repo.engine
    return _HostRecords(
        engine=engine,
        models=open_model_versions(
            engine,
            models_root=tmp_path / "models",
            handoffs_root=tmp_path / "handoffs",
            serving_dir=tmp_path / "serving",
        ),
        verdicts=GateVerdictStore(engine),
        loads=ModelLoadStore(engine),
        servability=ServabilityReportStore(engine),
        track_record=ForecastTrackRecordStore(engine),
    )


class _Models:
    """The stored models monitoring may load, by SHA-256: doubles scaling the actual load."""

    def __init__(self, actual: pd.DataFrame) -> None:
        self._series = actual.set_index("datetime")["load_mw"]
        self._factors: dict[str, tuple[float, datetime]] = {}

    def store(self, sha256: str, factor: float, *, cutoff: datetime = CUTOFF) -> None:
        self._factors[sha256] = (factor, cutoff)

    def load(self, sha256: str) -> DeclaredModel:
        if sha256 not in self._factors:
            raise ModelNotStoredError(f"No model {sha256} is stored")
        factor, cutoff = self._factors[sha256]
        golden = ARTIFACTS / "recursive_regression" / "format_v1" / DECLARATION_FILE
        declaration = Declaration.from_json(golden.read_text(encoding="utf-8")).model_copy(
            update={"task_id": DYNAMIC_HORIZON_FORECAST, "training_cutoff": cutoff}
        )
        return DeclaredModel(_ScaledActual(self._series, factor), declaration)


@dataclass(frozen=True)
class _DoubledVersions:
    """What monitoring asks of ``ModelVersions``: every answer is ``recorded``'s, only the files are doubles."""

    recorded: ModelVersions
    doubles: _Models

    def snapshot(self, task_id: str) -> TaskModelVersions:
        return self.recorded.snapshot(task_id)

    def plan(self, task: TaskDefinition, desired: ServingState) -> Reconciliation:
        return self.recorded.plan(task, desired)

    def load_serving(self, task: TaskDefinition, serving: RecordedActivation) -> LoadedServingModel:
        sha256 = serving.model_sha256
        return LoadedServingModel(self.doubles.load(sha256), sha256, serving)

    def load_platform(self, task: TaskDefinition, versions: TaskModelVersions) -> LoadedModel:
        sha256 = versions.platform_sha256
        assert sha256 is not None, "monitoring loads a platform model only when there is one"
        return LoadedModel(self.doubles.load(sha256), sha256)


@pytest.fixture
def models(actual: pd.DataFrame) -> _Models:
    return _Models(actual)


def _activate(
    records: _HostRecords,
    sha256: str,
    *,
    provenance: Provenance = Provenance.PLATFORM,
    at: datetime = AS_OF - timedelta(days=1),
    loaded: bool = True,
) -> RecordedActivation:
    """Write an activation; ``loaded`` also records the API's successful load of it."""
    recorded = record_activation(
        records.engine,
        TASK.task_id,
        sha256,
        provenance=provenance,
        basis_record_id=None if provenance is Provenance.PLATFORM else 1,
        at=at,
    )
    if loaded:
        _record_load(records, recorded, reason=None, at=at + timedelta(seconds=30))
    return recorded


def _record_load(
    records: _HostRecords, activation: RecordedActivation, *, reason: str | None, at: datetime
) -> None:
    records.loads.append(
        ModelLoad(
            task_id=TASK.task_id,
            model_sha256=activation.model_sha256,
            activation_id=activation.id,
            outcome=LoadOutcome.LOADED if reason is None else LoadOutcome.FAILED,
            reason=reason,
            attempted_at=at,
        )
    )


def _verdict(
    records: PlatformRecords,
    candidate: str,
    verdict: Verdict,
    *,
    at: datetime,
    opponent: str | None = None,
    provenance: Provenance = Provenance.PLATFORM,
) -> int:
    return records.verdicts.append(
        gate_verdict(TASK.task_id, candidate, opponent, verdict, provenance=provenance, at=at)
    ).id


def _monitor(
    runtime: TaskRuntime,
    records: PlatformRecords,
    models: _Models,
    *,
    pinned: str | None = None,
    as_of: datetime = AS_OF,
) -> MonitoringReport:
    desired = ServingState(TASK.task_id, pinned_model=pinned, auto_train=True)
    doubled = replace(records, models=_DoubledVersions(records.models, models))
    return monitor_serving(TASK, runtime, desired, doubled, as_of=as_of)


def _sources(report: MonitoringReport) -> set[WarningSource]:
    return {warning.source for warning in report.warnings}


def test_the_serving_model_is_replayed_and_judged_by_the_health_thresholds(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)

    report = _monitor(runtime, records, models)

    assert report.status is HealthStatus.HEALTHY
    assert report.warnings == ()
    [serving] = report.evaluations
    assert (serving.target, serving.sha256) == (EvaluationTarget.SERVING, PLATFORM)
    assert serving.provenance is Provenance.PLATFORM
    assert serving.core_metric_value == pytest.approx(5.0)
    assert serving.health is not None
    assert serving.health.status is HealthStatus.HEALTHY
    assert serving.origins > 300


def test_an_unhealthy_serving_model_warns(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.2)
    _activate(records, PLATFORM)

    report = _monitor(runtime, records, models)

    assert report.status is HealthStatus.WARNING
    assert _sources(report) == {WarningSource.HEALTH}
    assert "max_mape=10" in report.warnings[0].detail


def test_the_age_of_the_serving_models_training_cutoff_is_always_reported(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)

    serving = _monitor(runtime, records, models).serving

    assert serving is not None
    assert serving.training_cutoff == CUTOFF
    assert serving.training_cutoff_age == timedelta(days=15)
    assert not serving.pinned


def test_while_pinned_the_report_evaluates_the_serving_and_the_platform_model_each_named(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.03)
    models.store(HANDOFF, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=3))
    _activate(records, HANDOFF, provenance=Provenance.HANDOFF)

    report = _monitor(runtime, records, models, pinned=HANDOFF)

    assert report.status is HealthStatus.HEALTHY
    serving, platform = report.evaluations
    assert (serving.target, serving.sha256, serving.provenance) == (
        EvaluationTarget.SERVING,
        HANDOFF,
        Provenance.HANDOFF,
    )
    assert (platform.target, platform.sha256, platform.provenance) == (
        EvaluationTarget.PLATFORM,
        PLATFORM,
        Provenance.PLATFORM,
    )
    assert serving.core_metric_value == pytest.approx(5.0)
    assert platform.core_metric_value == pytest.approx(3.0)
    assert platform.beats_serving is True
    assert serving.beats_serving is None
    assert report.serving is not None and report.serving.pinned


def test_a_platform_model_that_has_not_beaten_the_pinned_hand_off_says_so(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.08)
    models.store(HANDOFF, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=3))
    _activate(records, HANDOFF, provenance=Provenance.HANDOFF)

    report = _monitor(runtime, records, models, pinned=HANDOFF)

    assert report.evaluations[1].beats_serving is False
    assert report.status is HealthStatus.HEALTHY


def test_an_unhealthy_platform_model_while_pinned_is_not_the_serving_models_health(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.2)
    models.store(HANDOFF, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=3))
    _activate(records, HANDOFF, provenance=Provenance.HANDOFF)

    report = _monitor(runtime, records, models, pinned=HANDOFF)

    platform = report.evaluations[1]
    assert platform.health is not None and platform.health.status is HealthStatus.WARNING
    assert report.status is HealthStatus.HEALTHY


def test_a_pinned_platform_model_reports_whether_the_standby_platform_model_changed(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    models.store(OTHER, 1.04)
    _activate(records, PLATFORM)

    unchanged = _monitor(runtime, records, models, pinned=PLATFORM).serving
    _verdict(records, OTHER, Verdict.PASSED, at=AS_OF - timedelta(hours=1), opponent=PLATFORM)
    changed = _monitor(runtime, records, models, pinned=PLATFORM)

    assert unchanged is not None and unchanged.pinned_platform
    assert unchanged.standby_platform_sha256 == PLATFORM
    assert not unchanged.standby_platform_changed
    assert changed.serving is not None and changed.serving.standby_platform_changed
    assert changed.serving.standby_platform_sha256 == OTHER
    assert [e.target for e in changed.evaluations] == [
        EvaluationTarget.SERVING,
        EvaluationTarget.PLATFORM,
    ]


def test_a_cleaned_up_platform_model_while_pinned_is_listed_as_not_evaluated(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    """Retention can delete an old platform model; the report says so instead of failing."""
    models.store(HANDOFF, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=3))
    _activate(records, HANDOFF, provenance=Provenance.HANDOFF)

    report = _monitor(runtime, records, models, pinned=HANDOFF)

    assert [e.target for e in report.evaluations] == [EvaluationTarget.SERVING]
    [missing] = report.unevaluated
    assert (missing.target, missing.sha256) == (EvaluationTarget.PLATFORM, PLATFORM)
    assert report.status is HealthStatus.HEALTHY


def _store(tmp_path: Path, provenance: Provenance, **declared: object) -> str:
    """Store a real artifact whose cutoff leaves the replay window only a few origins."""
    root = tmp_path / ("models" if provenance is Provenance.PLATFORM else "handoffs")
    cutoff = (LAST_HOUR - timedelta(hours=3)).isoformat()
    return store_golden_artifact(root, TASK.task_id, training_cutoff=cutoff, **declared)


def _monitor_stored(
    runtime: TaskRuntime, records: _HostRecords, *, pinned: str | None = None
) -> MonitoringReport:
    """Monitor the models really stored in ``records.models``, without a double."""
    desired = ServingState(TASK.task_id, pinned_model=pinned, auto_train=True)
    return monitor_serving(TASK, runtime, desired, records, as_of=AS_OF)


def test_a_serving_model_that_is_not_servable_fails_the_run(
    runtime: TaskRuntime, records: _HostRecords, tmp_path: Path
) -> None:
    """Its files hash to their name and would load; the platform as it is now cannot serve it."""
    _activate(records, _store(tmp_path, Provenance.PLATFORM, max_horizon_hours=24))

    with pytest.raises(ModelNotServableError, match=ServabilityRule.HORIZON_TOO_SHORT):
        _monitor_stored(runtime, records)


def test_a_standby_platform_model_that_is_not_servable_is_listed_as_not_evaluated(
    runtime: TaskRuntime, records: _HostRecords, tmp_path: Path
) -> None:
    platform = _store(tmp_path, Provenance.PLATFORM, max_horizon_hours=24)
    handoff = _store(tmp_path, Provenance.HANDOFF)
    _activate(records, platform, at=AS_OF - timedelta(days=3))
    _activate(records, handoff, provenance=Provenance.HANDOFF)

    report = _monitor_stored(runtime, records, pinned=handoff)

    assert [e.sha256 for e in report.evaluations] == [handoff]
    [refused] = report.unevaluated
    assert (refused.target, refused.sha256) == (EvaluationTarget.PLATFORM, platform)
    assert ServabilityRule.HORIZON_TOO_SHORT.value in refused.reason


def _day(days_before_as_of: int) -> datetime:
    """An hour before ``AS_OF``'s time of day, ``days_before_as_of`` calendar days earlier."""
    return AS_OF - timedelta(days=days_before_as_of, hours=1)


def _unservable(records: _HostRecords, sha256: str, *, at: datetime) -> None:
    records.servability.append(
        ServabilityCheck(
            task_id=TASK.task_id,
            model_sha256=sha256,
            provenance=Provenance.PLATFORM,
            servable=False,
            stage="load",
            violations=({"rule": "load-failed", "path": "model.txt", "message": "broken"},),
            platform_commit=None,
            checked_at=at,
        )
    )


@pytest.mark.parametrize(("days", "warns"), [(2, False), (3, True)])
def test_platform_training_without_a_win_warns_on_the_third_day(
    runtime: TaskRuntime, records: _HostRecords, models: _Models, days: int, warns: bool
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)
    _verdict(records, PLATFORM, Verdict.PASSED, at=_day(days))
    for day in range(days):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))

    report = _monitor(runtime, records, models)

    assert report.platform_days_without_win == days
    assert (WarningSource.NO_PLATFORM_WIN in _sources(report)) is warns
    assert (report.status is HealthStatus.WARNING) is warns


def test_a_day_without_any_training_result_still_counts_as_a_day_without_a_win(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    """Training that failed outright leaves no result, and the platform model went another
    day without an update (spec #456: someone learns it has not been updated for days)."""
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)
    _verdict(records, PLATFORM, Verdict.PASSED, at=_day(3))
    for day in (0, 2):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))

    report = _monitor(runtime, records, models)

    assert report.platform_days_without_win == 3
    assert WarningSource.NO_PLATFORM_WIN in _sources(report)


def test_a_win_the_day_before_as_of_ends_an_older_run_without_wins(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)
    for day in (6, 5, 4, 0):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))
    _verdict(records, PLATFORM, Verdict.PASSED, at=_day(1))

    report = _monitor(runtime, records, models)

    assert report.platform_days_without_win == 1
    assert WarningSource.NO_PLATFORM_WIN not in _sources(report)


def test_the_day_of_as_of_counts_once_its_training_left_a_result_even_unservable(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    """Whether today's training should have finished cannot be told from its schedule, so
    today counts only once a result of today is recorded; one that failed the servability
    check gets no verdict, yet it is today's result without a win."""
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)
    _verdict(records, PLATFORM, Verdict.PASSED, at=_day(3))
    for day in (2, 1):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))

    before = _monitor(runtime, records, models)
    _unservable(records, OTHER, at=_day(0))
    after = _monitor(runtime, records, models)

    assert before.platform_days_without_win == 2
    assert WarningSource.NO_PLATFORM_WIN not in _sources(before)
    assert after.platform_days_without_win == 3
    assert WarningSource.NO_PLATFORM_WIN in _sources(after)


def test_platform_training_that_never_won_counts_from_its_first_result(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)

    without_results = _monitor(runtime, records, models)
    for day in (2, 0):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))
    never_won = _monitor(runtime, records, models)

    assert without_results.platform_days_without_win == 0
    assert never_won.platform_days_without_win == 3
    assert WarningSource.NO_PLATFORM_WIN in _sources(never_won)


def test_days_without_a_win_end_at_as_of_and_ignore_later_records(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=4))
    _verdict(records, PLATFORM, Verdict.PASSED, at=_day(6))
    for day in (5, 4, 3):
        _verdict(records, OTHER, Verdict.FAILED, at=_day(day))
    _verdict(records, OTHER, Verdict.PASSED, at=_day(0))

    report = _monitor(runtime, records, models, as_of=AS_OF - timedelta(days=3))

    assert report.platform_days_without_win == 3
    assert WarningSource.NO_PLATFORM_WIN in _sources(report)


def test_a_desired_state_that_did_not_take_effect_warns_with_the_reconcilers_reason(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)

    report = _monitor(runtime, records, models, pinned=OTHER)

    assert _sources(report) == {WarningSource.DESIRED_NOT_IN_EFFECT}
    assert "reconcile-model-not-stored" in report.warnings[0].detail
    assert report.desired.rejection == "reconcile-model-not-stored"


def test_an_activation_the_api_has_not_loaded_warns_only_after_the_timeout(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    activated_at = AS_OF - timedelta(minutes=1)
    activation = _activate(records, PLATFORM, at=activated_at, loaded=False)
    _record_load(records, activation, reason="servability-file-not-allowed", at=activated_at)

    within = _monitor(runtime, records, models)
    late = _monitor(runtime, records, models, as_of=activated_at + API_LOAD_TIMEOUT * 2)

    assert within.status is HealthStatus.HEALTHY
    assert _sources(late) == {WarningSource.NOT_LOADED}
    assert "servability-file-not-allowed" in late.warnings[0].detail
    assert late.load is not None and not late.load.loaded


def test_a_pin_alone_with_everything_else_normal_is_healthy(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    models.store(PLATFORM, 1.05)
    models.store(HANDOFF, 1.05)
    _activate(records, PLATFORM, at=AS_OF - timedelta(days=3))
    _activate(records, HANDOFF, provenance=Provenance.HANDOFF)

    report = _monitor(runtime, records, models, pinned=HANDOFF)

    assert report.status is HealthStatus.HEALTHY
    assert report.warnings == ()


def test_before_any_activation_nothing_is_evaluated(
    runtime: TaskRuntime, records: _HostRecords, models: _Models
) -> None:
    report = _monitor(runtime, records, models)

    assert report.serving is None
    assert report.evaluations == ()
    assert report.status is HealthStatus.HEALTHY


def test_the_track_record_scores_only_forecasts_issued_by_the_serving_model(
    test_repo: TimeSeriesRepository,
    runtime: TaskRuntime,
    records: PlatformRecords,
    models: _Models,
    actual: pd.DataFrame,
) -> None:
    models.store(PLATFORM, 1.05)
    _activate(records, PLATFORM)
    series = actual.set_index("datetime")["load_mw"]
    for issued_at, sha256, factor in (
        (LAST_HOUR - timedelta(hours=30, minutes=45), PLATFORM, 1.04),
        (LAST_HOUR - timedelta(hours=20, minutes=45), OTHER, 1.5),
    ):
        targets = [issued_at.replace(minute=0) + timedelta(hours=h) for h in (1, 2, 3)]
        test_repo.issued_forecast_store.insert(
            IssuedForecast(
                issued_at=issued_at,
                load_anchor=issued_at.replace(minute=0) - timedelta(hours=1),
                status="normal",
                model_sha256=sha256,
                mlflow_model_version=None,
                steps=tuple(
                    IssuedForecastStep(hour, float(series[pd.Timestamp(hour)]) * factor)
                    for hour in targets
                ),
            )
        )

    report = _monitor(runtime, records, models)

    assert report.track_record is not None
    assert report.track_record.sha256 == PLATFORM
    assert report.track_record.pairs == 3
    assert report.track_record.core_metric_value == pytest.approx(4.0)
