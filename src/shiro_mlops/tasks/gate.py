"""The evaluation gate (評估閘門, ADR-0020 §2.3): does a candidate model beat its opponent?

The platform recomputes every verdict itself. Both models predict through the runner's
standard path (``predict_task`` with ``as_of=T``, inputs known by T), at every scheduled
issue time T of the window, and the output contract's scorer scores them against the
final actual load. Nothing a model carries about its own evaluation is trusted.

- **Window** (``evaluation_window``): issue times later than the later of both training
  cutoffs, in the ``GATE_WINDOW`` ending at ``as_of``, whose first target hour already
  has actual load. Every lead hour needs pairs on ``MIN_PAIR_DAYS`` calendar days of the
  origins the opponent was admitted at (all of them for the naive baseline), or the
  verdict is ``inconclusive``: too little data never fails a candidate.
- **Common origins and availability**: in a window long enough, a candidate admitted
  at fewer origins than its opponent fails. The core metric is computed only on origins
  both models were admitted at by the prediction input gate; too few days of pairs on
  them is ``inconclusive``.
- **Winning** (``judge``): a platform training result wins within the task's
  ``[gate] tolerance`` (a tie goes to the newer model); a hand-off must be strictly
  better. A core metric the window cannot support is ``inconclusive``, never ``failed``.
- **Cold start**: without an opponent model the opponent is the contract's naive
  baseline, which is never refused; with one, the naive score is still reported.
- **Verdict log** (``gate_candidate`` on a ``GateMatch``): ``failed`` is final for the
  candidate whoever the opponent; a ``passed`` holds only for its opponent and scorer
  version (``verdict_holds``); the same candidate, opponent and scorer version are never
  evaluated twice once final. ``inconclusive`` verdicts are evaluated again on request.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import numpy as np
import pandas as pd

from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL, ONE_HOUR_NS
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
    Verdict,
)
from shiro_mlops.data.hourly_actual_load import ONE_HOUR, floor_to_hour
from shiro_mlops.tasks.artifact import DeclaredModel, ServingInputs, serving_inputs
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.output_contracts import (
    ANOMALY_FLAG,
    HIGH_LOAD_ALERT,
    LOAD_CURVE,
    ORIGIN_COL,
    AnomalyFlag,
    Score,
    SyntheticAnomaly,
    get_output_contract,
)
from shiro_mlops.tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.tasks.runner import (
    VALIDATION_WINDOW,
    PreparedInputs,
    TaskRuntime,
    predict_prepared,
    prepare_inputs,
)
from shiro_mlops.tasks.types.base import PredictionData, TaskModel

GATE_WINDOW = VALIDATION_WINDOW
"""The gate scores the latest days platform training holds out for validation (ADR-0020 §2.3)."""
MIN_PAIR_DAYS = 7
"""Every lead hour needs scored pairs on this many calendar days, or the verdict is inconclusive."""
ISSUE_MINUTE = 15
"""Minute past each hour forecasts are issued at; ``issued_forecast_schedule`` runs on it, and
gate origins and standard backtest origins (``lab/backtest.py``) simulate it."""
_ISSUE_OFFSET = pd.Timedelta(minutes=ISSUE_MINUTE)


@dataclass(frozen=True)
class Contender:
    """A model in the gate, named by the SHA-256 of its artifact directory."""

    sha256: str
    model: DeclaredModel


@dataclass(frozen=True)
class RejectedOrigin:
    """An issue time at which the prediction input gate refused a model, and why."""

    origin: datetime
    reason: str


@dataclass(frozen=True)
class ContenderScore:
    """One model's result on the window: its score on the common origins and its admissions."""

    sha256: str
    score: Score
    admitted_origins: int
    rejected: tuple[RejectedOrigin, ...]

    def to_report(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "core_metric": self.score.core_metric,
            "qualified": self.score.qualified,
            "metrics": dict(self.score.metrics),
            "admitted_origins": self.admitted_origins,
            "rejected_origins": [
                {"origin": rejected.origin.isoformat(), "reason": rejected.reason}
                for rejected in self.rejected
            ],
        }


@dataclass(frozen=True)
class Standing:
    """What ``judge`` compares of one side.

    ``admitted_origins`` is ``None`` for the naive baseline, which the prediction input
    gate never refuses; ``qualified`` is the contract's necessary condition
    (``Score.qualified``).
    """

    core_metric: float | None
    admitted_origins: int | None = None
    qualified: bool = True


@dataclass(frozen=True)
class Judgement:
    """A verdict and the rule that decided it, in words for the report."""

    verdict: Verdict
    reason: str


def judge(
    candidate: Standing,
    opponent: Standing,
    *,
    provenance: Provenance,
    higher_is_better: bool,
    tolerance: float,
    enough_window: bool,
    enough_pairs: bool,
) -> Judgement:
    """Decide a verdict from both sides' standings, in the order ADR-0020 §2.3 sets.

    A window too short to judge (``enough_window`` false) is ``inconclusive``, however
    few origins the candidate was admitted at. In a window long enough, a candidate
    admitted at fewer origins than its opponent ``failed``, whatever its core metric
    and however few the pairs on the common origins. Then too few days of common pairs
    (``enough_pairs`` false) is ``inconclusive``, and so is a core metric either side
    lacks; a candidate outside the contract's necessary condition ``failed``. Otherwise
    a platform training result (``provenance`` platform) passes within the relative
    ``tolerance``, ties included, and a hand-off passes only when strictly better.
    """
    if not enough_window:
        return Judgement(
            Verdict.INCONCLUSIVE,
            f"fewer than {MIN_PAIR_DAYS} days of pairs at some lead hour on the origins "
            "the opponent could be scored at",
        )
    if (
        opponent.admitted_origins is not None
        and candidate.admitted_origins is not None
        and candidate.admitted_origins < opponent.admitted_origins
    ):
        return Judgement(
            Verdict.FAILED,
            f"candidate admitted at {candidate.admitted_origins} origins, fewer than the "
            f"opponent's {opponent.admitted_origins}",
        )
    if not enough_pairs:
        return Judgement(
            Verdict.INCONCLUSIVE,
            f"fewer than {MIN_PAIR_DAYS} days of pairs at some lead hour on the common origins",
        )
    if candidate.core_metric is None or opponent.core_metric is None:
        return Judgement(Verdict.INCONCLUSIVE, "the core metric cannot be computed in the window")
    if not candidate.qualified:
        return Judgement(Verdict.FAILED, "candidate misses the output contract's condition")
    if not opponent.qualified:
        return Judgement(Verdict.PASSED, "opponent misses the output contract's condition")
    ours, theirs = candidate.core_metric, opponent.core_metric
    if provenance is Provenance.HANDOFF:
        better = ours > theirs if higher_is_better else ours < theirs
        return Judgement(
            Verdict.PASSED if better else Verdict.FAILED,
            f"candidate {ours:.6g} {'is' if better else 'is not'} strictly better than {theirs:.6g}",
        )
    bound = theirs * (1.0 - tolerance) if higher_is_better else theirs * (1.0 + tolerance)
    within = ours >= bound if higher_is_better else ours <= bound
    return Judgement(
        Verdict.PASSED if within else Verdict.FAILED,
        f"candidate {ours:.6g} {'within' if within else 'beyond'} the "
        f"{'lower' if higher_is_better else 'upper'} bound {bound:.6g} "
        f"(opponent {theirs:.6g}, tolerance {tolerance:g})",
    )


@dataclass(frozen=True)
class GateEvaluation:
    """One evaluation of a candidate against an opponent (``None``: the naive baseline).

    ``window_start`` and ``window_end`` are the first and last origin of the window,
    ``None`` when it holds none. ``tolerance`` is ``None`` for a hand-off.
    """

    verdict: Verdict
    reason: str
    provenance: Provenance
    core_metric: str
    scorer_version: int
    tolerance: float | None
    window_start: datetime | None
    window_end: datetime | None
    origins: int
    candidate: ContenderScore
    opponent: ContenderScore | None
    naive: Score

    def to_verdict(self, task_id: str, *, evaluated_at: datetime) -> GateVerdict:
        """The row ``gate_verdict`` keeps of this evaluation."""
        return GateVerdict(
            task_id=task_id,
            candidate_sha256=self.candidate.sha256,
            candidate_provenance=self.provenance,
            opponent_sha256=None if self.opponent is None else self.opponent.sha256,
            verdict=self.verdict,
            scorer_version=self.scorer_version,
            core_metric=self.core_metric,
            tolerance=self.tolerance,
            candidate_core_metric=self.candidate.score.core_metric,
            opponent_core_metric=None if self.opponent is None else self.opponent.score.core_metric,
            naive_core_metric=self.naive.core_metric,
            window_start=self.window_start,
            window_end=self.window_end,
            report={
                "reason": self.reason,
                "origins": self.origins,
                "candidate": self.candidate.to_report(),
                "opponent": None if self.opponent is None else self.opponent.to_report(),
                "naive": {
                    "core_metric": self.naive.core_metric,
                    "metrics": dict(self.naive.metrics),
                },
            },
            evaluated_at=evaluated_at,
        )


def evaluation_window(
    cutoffs: Sequence[datetime], *, as_of: datetime, last_actual_hour: datetime | None
) -> tuple[pd.Timestamp, ...]:
    """Issue times later than every training cutoff, in the ``GATE_WINDOW`` ending at ``as_of``.

    Only issue times whose first target hour (the hour after the one holding the issue
    time) is at or before ``last_actual_hour`` count; ``None`` means no actual load yet.
    """
    if last_actual_hour is None:
        return ()
    after = pd.Timestamp(max(cutoffs))
    end = pd.Timestamp(as_of)
    start = end - GATE_WINDOW
    issue_times = pd.date_range(
        max(after, start).floor("h") + _ISSUE_OFFSET, end.floor("h") + _ISSUE_OFFSET, freq="h"
    )
    return tuple(
        origin
        for origin in issue_times
        if after < origin <= end
        and origin > start
        and origin.floor("h") + ONE_HOUR <= pd.Timestamp(last_actual_hour)
    )


def evaluate_gate(
    task: TaskDefinition,
    candidate: Contender,
    opponent: Contender | None,
    runtime: TaskRuntime,
    *,
    provenance: Provenance,
    as_of: datetime,
) -> GateEvaluation:
    """Score ``candidate`` and ``opponent`` (``None``: the naive baseline) on the window and judge.

    Writes nothing; ``gate_candidate`` records the verdict.
    """
    contract = get_output_contract(task.output_contract)
    actual = runtime.hourly_actual_load.series(
        start=None, end=floor_to_hour(as_of) + ONE_HOUR, known_by=None, subject=task.subject
    )
    actual = actual[actual[LOAD_MW_COL].notna()]
    last_actual = None if actual.empty else pd.Timestamp(actual[DATETIME_COL].max())
    sides = [candidate] if opponent is None else [candidate, opponent]
    origins = evaluation_window(
        [side.model.declaration.training_cutoff for side in sides],
        as_of=as_of,
        last_actual_hour=None if last_actual is None else last_actual.to_pydatetime(),
    )
    scoring = _SCORINGS[contract.name]
    runs = _predict_at_origins(task, sides, runtime, origins, scoring, last_actual)
    common = set(runs[0].predicted)
    for run in runs[1:]:
        common &= set(run.predicted)
    scores = [scoring.score(run, common, actual) for run in runs]
    naive = scoring.naive(runs[0], common, actual)
    opponent_standing = (
        Standing(naive.core_metric)
        if opponent is None
        else Standing(scores[1].core_metric, len(runs[1].predicted), scores[1].qualified)
    )
    tolerance = task.gate.tolerance if provenance is Provenance.PLATFORM else None
    judgement = judge(
        Standing(scores[0].core_metric, len(runs[0].predicted), scores[0].qualified),
        opponent_standing,
        provenance=provenance,
        higher_is_better=contract.higher_is_better,
        tolerance=task.gate.tolerance,
        enough_window=scoring.enough_pairs(
            list(origins) if opponent is None else sorted(runs[1].predicted), actual
        ),
        enough_pairs=scoring.enough_pairs(sorted(common), actual),
    )
    results = [
        ContenderScore(side.sha256, score, len(run.predicted), run.rejected)
        for side, run, score in zip(sides, runs, scores, strict=True)
    ]
    return GateEvaluation(
        verdict=judgement.verdict,
        reason=judgement.reason,
        provenance=provenance,
        core_metric=contract.core_metric,
        scorer_version=contract.scorer_version,
        tolerance=tolerance,
        window_start=origins[0].to_pydatetime() if origins else None,
        window_end=origins[-1].to_pydatetime() if origins else None,
        origins=len(origins),
        candidate=results[0],
        opponent=results[1] if opponent is not None else None,
        naive=naive,
    )


@dataclass(frozen=True)
class GateOutcome:
    """The verdict that stands for a candidate and opponent, and whether this call evaluated it."""

    recorded: RecordedGateVerdict
    evaluated: bool


def verdict_holds(
    verdict: GateVerdict, *, opponent_sha256: str | None, scorer_version: int
) -> bool:
    """Whether a ``passed`` verdict still lets its candidate replace ``opponent_sha256``.

    A pass holds only against the opponent it was reached against, under the scorer
    version it was reached with; otherwise it is stale and the candidate needs a new
    evaluation against the current opponent.
    """
    return (
        verdict.verdict is Verdict.PASSED
        and verdict.opponent_sha256 == opponent_sha256
        and verdict.scorer_version == scorer_version
    )


def standing_verdict(
    verdicts: Sequence[RecordedGateVerdict], *, opponent_sha256: str | None, scorer_version: int
) -> RecordedGateVerdict | None:
    """The verdict a new evaluation would not change: the candidate's ``failed``, or a holding pass.

    ``verdicts`` are one candidate's, oldest first. ``None`` means the candidate must be
    evaluated against ``opponent_sha256``.
    """
    for recorded in verdicts:
        if recorded.verdict.verdict is Verdict.FAILED:
            return recorded
    for recorded in reversed(verdicts):
        if verdict_holds(
            recorded.verdict, opponent_sha256=opponent_sha256, scorer_version=scorer_version
        ):
            return recorded
    return None


@dataclass(frozen=True)
class GateMatch:
    """One task's ``candidate`` against ``opponent`` (``None``: the naive baseline) as of a time.

    ``provenance`` is the candidate's; it picks the winning rule (``judge``).
    """

    task: TaskDefinition
    candidate: Contender
    opponent: Contender | None
    provenance: Provenance
    as_of: datetime

    def evaluate(self, runtime: TaskRuntime) -> GateEvaluation:
        """``evaluate_gate`` on this match; writes nothing."""
        return evaluate_gate(
            self.task,
            self.candidate,
            self.opponent,
            runtime,
            provenance=self.provenance,
            as_of=self.as_of,
        )


def gate_candidate(
    match: GateMatch,
    runtime: TaskRuntime,
    verdicts: GateVerdictStore,
    *,
    clock: Callable[[], datetime] = taiwan_now,
) -> GateOutcome:
    """The standing verdict on the match's candidate against its opponent, evaluating if needed.

    A ``failed`` verdict, or a ``passed`` one against the same opponent and scorer
    version, is returned without evaluating. Otherwise, ``inconclusive`` included, the
    candidate is evaluated and the new verdict appended, stamped by ``clock``.
    """
    task, opponent = match.task, match.opponent
    contract = get_output_contract(task.output_contract)
    standing = standing_verdict(
        verdicts.for_candidate(task.task_id, match.candidate.sha256),
        opponent_sha256=None if opponent is None else opponent.sha256,
        scorer_version=contract.scorer_version,
    )
    if standing is not None:
        return GateOutcome(recorded=standing, evaluated=False)
    evaluation = match.evaluate(runtime)
    recorded = verdicts.append(evaluation.to_verdict(task.task_id, evaluated_at=clock()))
    return GateOutcome(recorded=recorded, evaluated=True)


@dataclass
class _Run:
    """One model's predictions at each admitted origin, keyed by the origin's hour."""

    predicted: dict[pd.Timestamp, pd.DataFrame] = field(default_factory=dict)
    injected: dict[pd.Timestamp, dict[str, pd.DataFrame]] = field(default_factory=dict)
    rejected: tuple[RejectedOrigin, ...] = ()


class _ForecastContract(Protocol):
    """A contract scoring forecast pairs (``origin``, ``datetime``) against actual load."""

    @property
    def max_horizon_hours(self) -> int: ...

    def score(self, predictions: pd.DataFrame, actual_load: pd.DataFrame) -> Score: ...

    def naive_baseline(self, pairs: pd.DataFrame, actual_load: pd.DataFrame) -> pd.DataFrame: ...


class _Scoring(Protocol):
    """How the gate predicts a contract's models at an origin, pairs them and scores them."""

    def horizon(self, origin_hour: pd.Timestamp, last_actual: pd.Timestamp) -> int: ...

    def injections(self) -> Sequence[str]: ...

    def enough_pairs(self, origins: Sequence[pd.Timestamp], actual: pd.DataFrame) -> bool:
        """Whether ``origins`` hold enough pairs: the opponent's for the window, the common ones after."""
        ...

    def score(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score: ...

    def naive(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score: ...


@dataclass(frozen=True)
class _ForecastScoring:
    """A forecast contract: every lead hour up to the last actual hour, scored on its pairs."""

    contract: _ForecastContract

    def horizon(self, origin_hour: pd.Timestamp, last_actual: pd.Timestamp) -> int:
        """Lead hours worth predicting: none past the last actual hour."""
        hours = int((last_actual - origin_hour).total_seconds() // ONE_HOUR.total_seconds())
        return max(1, min(self.contract.max_horizon_hours, hours))

    def injections(self) -> Sequence[str]:
        return ()

    def enough_pairs(self, origins: Sequence[pd.Timestamp], actual: pd.DataFrame) -> bool:
        """Every lead hour has a target with actual load on ``MIN_PAIR_DAYS`` dates of ``origins``."""
        if not origins:
            return False
        leads = np.arange(1, self.contract.max_horizon_hours + 1) * ONE_HOUR_NS
        hours = pd.DatetimeIndex([origin.floor("h") for origin in origins])
        starts = hours.to_numpy(dtype="datetime64[ns]").astype(np.int64)
        known = pd.DatetimeIndex(actual[DATETIME_COL]).to_numpy(dtype="datetime64[ns]")
        paired = np.isin(starts[:, None] + leads[None, :], known.astype(np.int64))
        days = np.asarray([hour.date() for hour in hours])
        return all(len(set(days[paired[:, lead]])) >= MIN_PAIR_DAYS for lead in range(len(leads)))

    def score(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score:
        return self.contract.score(_frames(run.predicted, common), actual)

    def naive(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score:
        pairs = _frames(run.predicted, common)
        if pairs.empty:
            return Score(core_metric=None)
        naive = self.contract.naive_baseline(pairs[[ORIGIN_COL, DATETIME_COL]], actual)
        return self.contract.score(naive, actual)


@dataclass(frozen=True)
class _AnomalyScoring:
    """The anomaly flag scores each origin's newest window, clean and with each anomaly injected."""

    contract: AnomalyFlag

    def horizon(self, origin_hour: pd.Timestamp, last_actual: pd.Timestamp) -> int:
        return 1

    def injections(self) -> Sequence[str]:
        return tuple(SyntheticAnomaly)

    def enough_pairs(self, origins: Sequence[pd.Timestamp], actual: pd.DataFrame) -> bool:
        return len({origin.date() for origin in origins}) >= MIN_PAIR_DAYS

    def score(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score:
        return self.contract.score(
            _frames(run.predicted, common),
            {
                kind: _frames({o: run.injected[o][kind] for o in run.injected}, common)
                for kind in SyntheticAnomaly
            },
        )

    def naive(self, run: _Run, common: set[pd.Timestamp], actual: pd.DataFrame) -> Score:
        never = self.contract.naive_baseline(_frames(run.predicted, common))
        return self.contract.score(never, dict.fromkeys(SyntheticAnomaly, never))


_SCORINGS: Mapping[str, _Scoring] = MappingProxyType(
    {
        LOAD_CURVE.name: _ForecastScoring(LOAD_CURVE),
        HIGH_LOAD_ALERT.name: _ForecastScoring(HIGH_LOAD_ALERT),
        ANOMALY_FLAG.name: _AnomalyScoring(ANOMALY_FLAG),
    }
)
"""How the gate scores each output contract, by the contract's name."""


def _frames(
    by_origin: Mapping[pd.Timestamp, pd.DataFrame], origins: set[pd.Timestamp]
) -> pd.DataFrame:
    frames = [frame for origin, frame in sorted(by_origin.items()) if origin in origins]
    if not frames:
        return pd.DataFrame(columns=[ORIGIN_COL, DATETIME_COL])
    return pd.concat(frames, ignore_index=True)


def _predict_at_origins(
    task: TaskDefinition,
    sides: Sequence[Contender],
    runtime: TaskRuntime,
    origins: Sequence[pd.Timestamp],
    scoring: _Scoring,
    last_actual: pd.Timestamp | None,
) -> list[_Run]:
    """Each side's predictions at every origin through the runner's standard path.

    Sides declaring the same inputs share one read of them per origin; a refused
    origin is recorded with the input gate's reason.
    """
    runs = [_Run() for _ in sides]
    rejected: list[list[RejectedOrigin]] = [[] for _ in sides]
    for origin in origins:
        assert last_actual is not None, "an origin in the window implies actual load"
        hour = origin.floor("h")
        horizon = scoring.horizon(hour, last_actual)
        prepared: dict[ServingInputs, PreparedInputs | TaskUnavailableError] = {}
        for side, run, refused in zip(sides, runs, rejected, strict=True):
            inputs = serving_inputs(side.model)
            if inputs not in prepared:
                prepared[inputs] = _prepare(task, side.model, runtime, origin, horizon)
            found = prepared[inputs]
            try:
                if isinstance(found, TaskUnavailableError):
                    raise found
                predicted = _labelled(side.model, found, hour)
                injected = {
                    kind: _labelled(_injected(side.model, kind), found, hour)
                    for kind in scoring.injections()
                }
            except TaskUnavailableError as error:
                refused.append(RejectedOrigin(origin.to_pydatetime(), str(error)))
                continue
            run.predicted[hour] = predicted
            if injected:
                run.injected[hour] = injected
    for run, refused in zip(runs, rejected, strict=True):
        run.rejected = tuple(refused)
    return runs


def _prepare(
    task: TaskDefinition,
    model: DeclaredModel,
    runtime: TaskRuntime,
    origin: pd.Timestamp,
    horizon: int,
) -> PreparedInputs | TaskUnavailableError:
    try:
        return prepare_inputs(
            task, model, runtime, as_of=origin.to_pydatetime(), horizon_hours=horizon
        )
    except TaskUnavailableError as error:
        return error


def _labelled(model: DeclaredModel, prepared: PreparedInputs, hour: pd.Timestamp) -> pd.DataFrame:
    return predict_prepared(model, prepared).predictions.assign(**{ORIGIN_COL: hour})


@dataclass(frozen=True)
class _InjectedLoad:
    """Predicts on load history carrying one synthetic anomaly; never saved."""

    model: TaskModel
    kind: str

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return self.model.predict(
            dataclasses.replace(
                data, load_history=ANOMALY_FLAG.inject(data.load_history, self.kind)
            )
        )

    def save(self, directory: Path) -> None:
        raise TypeError("A model with injected load is never saved")


def _injected(model: DeclaredModel, kind: str) -> DeclaredModel:
    return DeclaredModel(_InjectedLoad(model.model, kind), model.declaration)
