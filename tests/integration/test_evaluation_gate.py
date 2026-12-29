"""The evaluation gate through the runner (spec seam 1): verdicts from models scored on persisted data.

Expected values come from the spec's examples and ADR-0020 §2.3. The model doubles
predict the persisted actual load scaled by a known factor, so their MAPE on any window
is that factor's error exactly.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdictStore, Verdict
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.tasks.artifact import DeclaredModel, read_artifact
from shiro_mlops.tasks.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.gate import (
    Contender,
    ContenderScore,
    GateEvaluation,
    GateMatch,
    evaluate_gate,
    gate_candidate,
)
from shiro_mlops.tasks.output_contracts import LoadCurve
from shiro_mlops.tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.tasks.runner import TaskRuntime
from shiro_mlops.tasks.types.base import PredictionData
from tests.helpers import (
    canonical_observation_batch,
    fixture_clock,
    task_runtime,
    write_derived_load,
)

ARTIFACTS = Path(__file__).parents[1] / "fixtures" / "artifacts"
HIGH_LOAD_ALERT = "high_load_alert"
LOAD_PATTERN_ANOMALY = "load_pattern_anomaly"
LAST_HOUR = datetime(2026, 11, 30, 23, 0)
AS_OF = LAST_HOUR + timedelta(minutes=30)
HOURS = 24 * 40
FULL_WINDOW_CUTOFF = AS_OF - timedelta(days=15)
TEN_DAY_CUTOFF = datetime(2026, 11, 20, 23, 0)
A, B, C = "a" * 64, "b" * 64, "c" * 64


def _trending_load(hours: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """A daily pattern on a rising trend, so the week-ago naive baseline misses by about 8%."""
    times = pd.date_range(end=LAST_HOUR, periods=hours, freq="h")
    daily = np.sin(2 * np.pi * times.hour / 24.0)
    load = pd.DataFrame(
        {"datetime": times, "load_mw": 30000.0 + 3000.0 * daily + 20.0 * np.arange(hours)}
    )
    weather = pd.DataFrame(
        {"datetime": times, "temperature": 28.0 + 4.0 * daily, "relative_humidity": 75.0}
    )
    return load, weather


def _seed(repository: TimeSeriesRepository, load: pd.DataFrame, weather: pd.DataFrame) -> None:
    write_derived_load(repository.engine, load)
    repository.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )


@pytest.fixture
def actual() -> pd.DataFrame:
    return _trending_load(HOURS)[0]


@pytest.fixture
def runtime(test_repo: TimeSeriesRepository, actual: pd.DataFrame) -> TaskRuntime:
    _seed(test_repo, actual, _trending_load(HOURS)[1])
    return task_runtime(test_repo)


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
        raise AssertionError("the gate never saves a model")


@dataclass(frozen=True)
class _RefusedBefore:
    """A ``_ScaledActual`` the prediction input gate refuses at every anchor before ``admitted_from``."""

    scaled: _ScaledActual
    admitted_from: datetime

    def predict(self, data: PredictionData) -> pd.DataFrame:
        if pd.Timestamp(data.anchor) < pd.Timestamp(self.admitted_from):
            raise TaskUnavailableError("inputs missing at this anchor")
        return self.scaled.predict(data)

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


@dataclass(frozen=True)
class _NeverHighLoad:
    """Never alerts: every hour is predicted below the threshold."""

    def predict(self, data: PredictionData) -> pd.DataFrame:
        hours = pd.DatetimeIndex(pd.to_datetime(data.weather["datetime"]))
        return pd.DataFrame(
            {
                "datetime": hours,
                "is_high_load": False,
                "probability": 0.0,
                "threshold_mw": 30000.0,
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


@dataclass(frozen=True)
class _DayOverDayJump:
    """Flags the window ending at the anchor when its load moved over 5% from a day earlier."""

    def predict(self, data: PredictionData) -> pd.DataFrame:
        load = data.load_history.sort_values("datetime")["load_mw"].to_numpy()
        jump = abs(load[-1] / load[-25] - 1.0)
        return pd.DataFrame(
            {
                "datetime": [data.anchor],
                "anomaly_score": [jump],
                "is_anomaly": [jump > 0.05],
                "threshold": [0.05],
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


def _declaration(task_type: str, task_id: str, cutoff: datetime) -> Declaration:
    golden = ARTIFACTS / task_type / "format_v1" / DECLARATION_FILE
    declaration = Declaration.from_json(golden.read_text(encoding="utf-8"))
    return declaration.model_copy(update={"task_id": task_id, "training_cutoff": cutoff})


def _load_curve_model(
    actual: pd.DataFrame, sha256: str, factor: float, *, cutoff: datetime = FULL_WINDOW_CUTOFF
) -> Contender:
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, cutoff)
    return Contender(sha256, DeclaredModel(_ScaledActual(series, factor), declaration))


def _evaluate(
    runtime: TaskRuntime,
    candidate: Contender,
    opponent: Contender | None,
    *,
    provenance: Provenance = Provenance.PLATFORM,
):
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    return evaluate_gate(GateMatch(task, candidate, opponent, provenance, as_of=AS_OF), runtime)


@pytest.fixture
def verdicts(test_repo: TimeSeriesRepository) -> GateVerdictStore:
    return GateVerdictStore(test_repo.engine)


def _gate(runtime: TaskRuntime, verdicts: GateVerdictStore, candidate, opponent):
    match = GateMatch(
        deployed_task(DYNAMIC_HORIZON_FORECAST), candidate, opponent, Provenance.PLATFORM, AS_OF
    )
    return gate_candidate(match, runtime, verdicts, clock=fixture_clock)


def test_a_platform_result_within_tolerance_passes_and_keeps_its_verdict(
    runtime: TaskRuntime, actual: pd.DataFrame, verdicts: GateVerdictStore
) -> None:
    """Platform model MAPE 5.00, training result 5.20, tolerance 5%: passed (bound 5.25)."""
    candidate, opponent = _load_curve_model(actual, A, 1.052), _load_curve_model(actual, B, 1.05)
    first = _gate(runtime, verdicts, candidate, opponent)

    again = _gate(runtime, verdicts, candidate, opponent)

    verdict = first.recorded.verdict
    assert verdict.verdict is Verdict.PASSED
    assert verdict.candidate_core_metric == pytest.approx(5.2)
    assert verdict.opponent_core_metric == pytest.approx(5.0)
    assert verdict.naive_core_metric == pytest.approx(8.0, abs=1.5)
    assert (verdict.tolerance, verdict.scorer_version, verdict.core_metric) == (0.05, 1, "mape")
    assert verdict.report["candidate"]["admitted_origins"] == verdict.report["origins"] > 300
    assert first.evaluated and not again.evaluated
    assert again.recorded == first.recorded
    assert verdicts.for_candidate(DYNAMIC_HORIZON_FORECAST, A) == (first.recorded,)


def test_a_platform_result_beyond_tolerance_fails_for_good(
    runtime: TaskRuntime, actual: pd.DataFrame, verdicts: GateVerdictStore
) -> None:
    """MAPE 5.00 against 5.30 fails; a failed candidate is never evaluated again, whoever the opponent."""
    candidate = _load_curve_model(actual, A, 1.053)
    failed = _gate(runtime, verdicts, candidate, _load_curve_model(actual, B, 1.05))

    against_weaker = _gate(runtime, verdicts, candidate, _load_curve_model(actual, C, 1.30))

    assert failed.recorded.verdict.verdict is Verdict.FAILED
    assert not against_weaker.evaluated
    assert against_weaker.recorded == failed.recorded


def test_a_handoff_that_only_ties_the_serving_model_fails(
    runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    """Serving model MAPE 5.00, hand-off 5.00: failed, the serving model stays."""
    evaluation = _evaluate(
        runtime,
        _load_curve_model(actual, A, 1.05),
        _load_curve_model(actual, B, 0.95),
        provenance=Provenance.HANDOFF,
    )

    assert evaluation.verdict is Verdict.FAILED
    assert evaluation.tolerance is None


def test_without_a_platform_model_the_opponent_is_the_naive_baseline(
    runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    evaluation = _evaluate(runtime, _load_curve_model(actual, A, 1.05), None)

    assert evaluation.opponent is None
    assert evaluation.verdict is Verdict.PASSED
    assert evaluation.naive.core_metric is not None
    assert evaluation.naive.core_metric > 5.0


def test_a_window_without_any_high_load_hour_is_inconclusive_not_failed(
    test_repo: TimeSeriesRepository,
) -> None:
    times = pd.date_range(end=LAST_HOUR, periods=HOURS, freq="h")
    flat = pd.DataFrame({"datetime": times, "load_mw": 30000.0})
    _seed(
        test_repo,
        flat,
        pd.DataFrame({"datetime": times, "temperature": 28.0, "relative_humidity": 75.0}),
    )
    task = deployed_task(HIGH_LOAD_ALERT)
    candidate = Contender(
        A,
        DeclaredModel(
            _NeverHighLoad(),
            _declaration("direct_classification", HIGH_LOAD_ALERT, FULL_WINDOW_CUTOFF),
        ),
    )

    match = GateMatch(task, candidate, None, Provenance.PLATFORM, as_of=AS_OF)
    evaluation = evaluate_gate(match, task_runtime(test_repo))

    assert evaluation.verdict is Verdict.INCONCLUSIVE
    assert evaluation.candidate.score.core_metric is None


def test_anomaly_flags_are_scored_on_windows_with_injected_anomalies(
    runtime: TaskRuntime,
) -> None:
    """Every model of the anomaly flag contract is scored on the same injected windows."""
    task = deployed_task(LOAD_PATTERN_ANOMALY)
    candidate = Contender(
        A,
        DeclaredModel(
            _DayOverDayJump(),
            _declaration("unsupervised_reconstruction", LOAD_PATTERN_ANOMALY, FULL_WINDOW_CUTOFF),
        ),
    )

    evaluation = evaluate_gate(
        GateMatch(task, candidate, None, Provenance.PLATFORM, as_of=AS_OF), runtime
    )

    metrics = evaluation.candidate.score.metrics
    assert (metrics["false_positive_rate"], metrics["recall_sudden_drop"]) == (0.0, 1.0)
    assert metrics["recall_level_shift"] == 1.0
    assert evaluation.naive.core_metric == 0.0
    assert evaluation.verdict is Verdict.PASSED


def test_a_pass_against_one_opponent_is_evaluated_again_against_another(
    runtime: TaskRuntime, actual: pd.DataFrame, verdicts: GateVerdictStore
) -> None:
    candidate = _load_curve_model(actual, A, 1.052)
    against_b = _gate(runtime, verdicts, candidate, _load_curve_model(actual, B, 1.05))

    against_c = _gate(runtime, verdicts, candidate, _load_curve_model(actual, C, 1.01))

    assert against_c.evaluated
    assert against_c.recorded.verdict.opponent_sha256 == C
    assert against_c.recorded.verdict.verdict is Verdict.FAILED
    assert verdicts.for_candidate(DYNAMIC_HORIZON_FORECAST, A) == (
        against_b.recorded,
        against_c.recorded,
    )


def test_a_pass_under_an_older_scorer_version_is_stale(
    runtime: TaskRuntime,
    actual: pd.DataFrame,
    verdicts: GateVerdictStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, opponent = _load_curve_model(actual, A, 1.052), _load_curve_model(actual, B, 1.05)
    old = _gate(runtime, verdicts, candidate, opponent)
    monkeypatch.setattr(LoadCurve, "scorer_version", LoadCurve.scorer_version + 1)

    new = _gate(runtime, verdicts, candidate, opponent)

    assert new.evaluated
    assert new.recorded.verdict.scorer_version == old.recorded.verdict.scorer_version + 1


def test_ten_days_of_origins_after_the_training_cutoffs_is_inconclusive_until_evaluated_again(
    runtime: TaskRuntime, actual: pd.DataFrame, verdicts: GateVerdictStore
) -> None:
    """A perfect candidate is still inconclusive: lead 168 has pairs on fewer than 7 days."""
    candidate = _load_curve_model(actual, A, 1.0, cutoff=TEN_DAY_CUTOFF)
    opponent = _load_curve_model(actual, B, 1.05)
    first = _gate(runtime, verdicts, candidate, opponent)

    again = _gate(runtime, verdicts, candidate, opponent)

    assert first.recorded.verdict.verdict is Verdict.INCONCLUSIVE
    assert first.recorded.verdict.window_start is not None
    assert first.recorded.verdict.window_start > TEN_DAY_CUTOFF
    assert again.evaluated
    assert again.recorded.id != first.recorded.id


def test_too_few_days_both_models_were_admitted_at_is_inconclusive(
    runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    """The opponent is admitted only on the last 5 days: 5 days of common pairs is inconclusive."""
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, FULL_WINDOW_CUTOFF)
    refused = _RefusedBefore(_ScaledActual(series, 1.10), AS_OF - timedelta(days=5))
    opponent = Contender(B, DeclaredModel(refused, declaration))

    evaluation = _evaluate(runtime, _load_curve_model(actual, A, 1.0), opponent)

    assert evaluation.opponent is not None
    assert evaluation.opponent.admitted_origins < evaluation.candidate.admitted_origins
    assert evaluation.verdict is Verdict.INCONCLUSIVE


def test_ten_days_of_origins_are_inconclusive_even_for_a_candidate_admitted_at_fewer(
    runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    """Spec #479: 10 days after the training cutoffs is inconclusive; lower availability
    cannot fail a candidate before the window could judge it (ADR-0020 §2.3)."""
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, TEN_DAY_CUTOFF)
    refused = _RefusedBefore(_ScaledActual(series, 1.0), TEN_DAY_CUTOFF + timedelta(days=2))
    candidate = Contender(A, DeclaredModel(refused, declaration))

    evaluation = _evaluate(runtime, candidate, _load_curve_model(actual, B, 1.05))

    assert evaluation.opponent is not None
    assert evaluation.candidate.admitted_origins < evaluation.opponent.admitted_origins
    assert evaluation.verdict is Verdict.INCONCLUSIVE


def test_a_candidate_admitted_on_far_fewer_days_of_a_full_window_fails(
    runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    """Spec #479: lower availability loses once the window could judge; here the common
    origins span only the last 2 days, yet the verdict is ``failed``, not inconclusive."""
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, FULL_WINDOW_CUTOFF)
    refused = _RefusedBefore(_ScaledActual(series, 1.0), AS_OF - timedelta(days=2))
    candidate = Contender(A, DeclaredModel(refused, declaration))

    evaluation = _evaluate(runtime, candidate, _load_curve_model(actual, B, 1.05))

    assert evaluation.verdict is Verdict.FAILED


SCHEDULED_WRITE_DELAY = timedelta(hours=1, minutes=5)


def _written_on_schedule(test_repo: TimeSeriesRepository, hours: int) -> TaskRuntime:
    """``hours`` of load written as the derivation schedule writes it: hour ``hh`` is known from ``(hh+1):05``.

    At an issue time ``hh:15`` the newest known load hour is therefore ``hh-1``, not ``hh``.
    """
    load, weather = _trending_load(hours)
    in_window = load["datetime"] > pd.Timestamp(AS_OF - timedelta(days=16))
    _seed(test_repo, load[~in_window], weather)
    for row in load[in_window].itertuples(index=False):
        written_at = (row.datetime + SCHEDULED_WRITE_DELAY).to_pydatetime()
        HourlyActualLoadStore(test_repo.engine, clock=lambda at=written_at: at).write(
            pd.DataFrame({"datetime": [row.datetime], "load_mw": [row.load_mw]})
        )
    return task_runtime(test_repo)


@pytest.fixture
def runtime_written_on_schedule(test_repo: TimeSeriesRepository) -> TaskRuntime:
    return _written_on_schedule(test_repo, HOURS)


def test_origins_before_any_load_was_known_do_not_raise_the_lead_hours_required(
    test_repo: TimeSeriesRepository, actual: pd.DataFrame
) -> None:
    """Load back-filled a day into the window: the origins before it have no anchor, so
    serving reaches no lead hour from them, and the 13 days after still decide the verdict."""
    backfilled_at = AS_OF - timedelta(days=13)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(_trending_load(HOURS)[1].assign(location="Taipei"))
    )
    backfilled = actual["datetime"] + SCHEDULED_WRITE_DELAY <= pd.Timestamp(backfilled_at)
    HourlyActualLoadStore(test_repo.engine, clock=lambda: backfilled_at).write(actual[backfilled])
    for row in actual[~backfilled].itertuples(index=False):
        written_at = (row.datetime + SCHEDULED_WRITE_DELAY).to_pydatetime()
        HourlyActualLoadStore(test_repo.engine, clock=lambda at=written_at: at).write(
            pd.DataFrame({"datetime": [row.datetime], "load_mw": [row.load_mw]})
        )

    evaluation = _evaluate(task_runtime(test_repo), _load_curve_model(actual, A, 1.05), None)

    assert evaluation.candidate.rejected
    assert evaluation.verdict is Verdict.PASSED


def _seed_known_late(
    test_repo: TimeSeriesRepository, late: pd.Series, known_at: Callable[[pd.Timestamp], datetime]
) -> TaskRuntime:
    """The trending load known in time, but the hours ``late`` marks known from ``known_at(hour)``."""
    load, weather = _trending_load(HOURS)
    _seed(test_repo, load[~late], weather)
    for written_at, rows in load[late].groupby(load["datetime"][late].map(known_at)):
        HourlyActualLoadStore(
            test_repo.engine, clock=lambda at=written_at: at.to_pydatetime()
        ).write(rows)
    return task_runtime(test_repo)


def _load_outage(test_repo: TimeSeriesRepository, start: datetime, end: datetime) -> TaskRuntime:
    """Load from ``start`` is known only once the outage is over at ``end``, all at once."""
    hours = _trending_load(HOURS)[0]["datetime"]
    return _seed_known_late(test_repo, hours.between(start, end, inclusive="left"), lambda _: end)


def _stale_refusals(side: ContenderScore) -> int:
    return sum("Stale load anchor" in rejected.reason for rejected in side.rejected)


@pytest.mark.parametrize(
    ("factor", "verdict"), [(1.05, Verdict.PASSED), (1.30, Verdict.FAILED)], ids=["better", "worse"]
)
def test_an_outage_leaving_the_window_long_enough_does_not_change_the_verdict_against_naive(
    test_repo: TimeSeriesRepository, actual: pd.DataFrame, factor: float, verdict: Verdict
) -> None:
    """A 30-hour outage: its origins past the stale lag are refused, and every day keeps others."""
    runtime = _load_outage(test_repo, datetime(2026, 11, 19, 10), datetime(2026, 11, 20, 16))

    evaluation = _evaluate(runtime, _load_curve_model(actual, A, factor), None)

    assert _stale_refusals(evaluation.candidate) == len(evaluation.candidate.rejected) == 28
    assert evaluation.verdict is verdict


def test_a_window_of_stale_anchors_only_is_inconclusive_against_naive(
    test_repo: TimeSeriesRepository, actual: pd.DataFrame
) -> None:
    """Every hour is known four hours late, so serving can predict at no origin of the window."""
    late = actual["datetime"] > pd.Timestamp(AS_OF - timedelta(days=16))
    runtime = _seed_known_late(test_repo, late, lambda hour: hour + timedelta(hours=4))

    evaluation = _evaluate(runtime, _load_curve_model(actual, A, 1.0), None)

    assert evaluation.candidate.admitted_origins == 0
    assert _stale_refusals(evaluation.candidate) == evaluation.origins > 300
    assert evaluation.verdict is Verdict.INCONCLUSIVE


def test_anomaly_flags_on_six_days_without_stale_anchors_are_inconclusive_against_naive(
    test_repo: TimeSeriesRepository,
) -> None:
    """An outage up to November 25: 14 days of origins, but serving can predict on the last 6."""
    runtime = _load_outage(test_repo, datetime(2026, 11, 16, 20), datetime(2026, 11, 25))
    declaration = _declaration(
        "unsupervised_reconstruction", LOAD_PATTERN_ANOMALY, FULL_WINDOW_CUTOFF
    )
    candidate = Contender(A, DeclaredModel(_DayOverDayJump(), declaration))
    match = GateMatch(
        deployed_task(LOAD_PATTERN_ANOMALY), candidate, None, Provenance.PLATFORM, as_of=AS_OF
    )

    evaluation = evaluate_gate(match, runtime)

    assert _stale_refusals(evaluation.candidate) == 8 * 24
    assert evaluation.verdict is Verdict.INCONCLUSIVE


def _statements(engine: Engine, evaluate: Callable[[], GateEvaluation]) -> int:
    """How many statements ``evaluate`` sends to the database."""
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        evaluate()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(seen)


def test_sides_declaring_the_same_inputs_share_one_read_of_them_per_origin(
    test_repo: TimeSeriesRepository, runtime: TaskRuntime, actual: pd.DataFrame
) -> None:
    """An opponent model costs no read beyond the candidate's, unless it declares other inputs."""
    one_day_ago = AS_OF - timedelta(days=1)
    candidate = _load_curve_model(actual, A, 1.05, cutoff=one_day_ago)
    same_inputs = _load_curve_model(actual, B, 1.05, cutoff=one_day_ago)
    declaration = same_inputs.model.declaration
    weather = declaration.inputs.weather.model_copy(update={"fields": ("temperature",)})
    other_inputs = Contender(
        C,
        DeclaredModel(
            same_inputs.model.model,
            declaration.model_copy(
                update={"inputs": declaration.inputs.model_copy(update={"weather": weather})}
            ),
        ),
    )

    def reads_against(opponent: Contender | None) -> int:
        return _statements(test_repo.engine, lambda: _evaluate(runtime, candidate, opponent))

    alone = reads_against(None)

    assert reads_against(same_inputs) == alone
    assert reads_against(other_inputs) > alone


@dataclass
class _RecordingHours:
    """A ``_ScaledActual`` that records how many hours each prediction held."""

    scaled: _ScaledActual
    hours: list[int] = field(default_factory=list)

    def predict(self, data: PredictionData) -> pd.DataFrame:
        predicted = self.scaled.predict(data)
        self.hours.append(len(predicted))
        return predicted

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


def test_load_known_an_hour_late_is_predicted_as_serving_would_and_judged_on_those_lead_hours(
    runtime_written_on_schedule: TaskRuntime, actual: pd.DataFrame
) -> None:
    """Serving predicts at most 168 hours from the newest known load hour, so with that
    hour one behind the issue time's the last lead hour is never served: the gate asks
    no model for more, and judges on the lead hours serving produces."""
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, FULL_WINDOW_CUTOFF)
    recording = _RecordingHours(_ScaledActual(series, 1.052))

    evaluation = _evaluate(
        runtime_written_on_schedule,
        Contender(A, DeclaredModel(recording, declaration)),
        _load_curve_model(actual, B, 1.05),
    )

    assert max(recording.hours) == 168
    assert set(evaluation.candidate.score.metrics) == {
        f"mape_lead_{lead}" for lead in range(1, 168)
    }
    assert evaluation.candidate.score.core_metric == pytest.approx(5.2)
    assert evaluation.verdict is Verdict.PASSED


HOURS_COVERING_THE_ALERT_LOOKBACK = 24 * 50


def test_a_trained_high_load_alert_model_is_gated_when_load_is_known_an_hour_late(
    test_repo: TimeSeriesRepository,
) -> None:
    """The trained classifier refuses target hours past 168 from the anchor, so the gate
    asks it for no more, and judges it on the lead hours it serves.

    With the anchor an hour behind the issue time, serving covers leads 0 to 167, and lead 0
    is not scored. The 335 origins have 335 down to 1 target hours left before the last
    actual hour, each counted up to 167: 167 * 168 / 2 + 168 * 167 = 42084 pairs.
    """
    runtime = _written_on_schedule(test_repo, HOURS_COVERING_THE_ALERT_LOOKBACK)
    golden = read_artifact(ARTIFACTS / "direct_classification" / "format_v1")
    declaration = _declaration("direct_classification", HIGH_LOAD_ALERT, FULL_WINDOW_CUTOFF)
    candidate = Contender(A, DeclaredModel(golden.model, declaration))
    match = GateMatch(
        deployed_task(HIGH_LOAD_ALERT), candidate, None, Provenance.PLATFORM, as_of=AS_OF
    )

    evaluation = evaluate_gate(match, runtime)

    assert not evaluation.candidate.rejected
    assert evaluation.verdict is not Verdict.INCONCLUSIVE
    assert evaluation.candidate.score.metrics["pairs"] == 42084
    assert evaluation.naive.metrics["pairs"] == 42084


@dataclass(frozen=True)
class _FirstDayOnly:
    """A ``_ScaledActual`` that predicts only the 24 hours after the anchor, whatever was asked."""

    scaled: _ScaledActual

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return self.scaled.predict(data).head(24)

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


@pytest.mark.parametrize("short_side", ["candidate", "opponent"])
def test_a_lead_hour_either_side_left_unpaired_is_inconclusive(
    runtime: TaskRuntime, actual: pd.DataFrame, short_side: str
) -> None:
    """Spec #479: every lead hour needs 7 days of pairs; target hours with actual load
    are not pairs until the model predicts them."""
    series = actual.set_index("datetime")["load_mw"]
    declaration = _declaration("recursive_regression", DYNAMIC_HORIZON_FORECAST, FULL_WINDOW_CUTOFF)
    short = Contender(A, DeclaredModel(_FirstDayOnly(_ScaledActual(series, 1.0)), declaration))
    full = _load_curve_model(actual, B, 1.05)
    candidate, opponent = (short, full) if short_side == "candidate" else (full, short)

    evaluation = _evaluate(runtime, candidate, opponent)

    assert evaluation.verdict is Verdict.INCONCLUSIVE
