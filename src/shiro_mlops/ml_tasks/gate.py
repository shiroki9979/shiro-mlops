"""The evaluation gate (評估閘門, ADR-0020 §2.3): does a candidate model beat its opponent?

The platform recomputes every verdict itself. Both models predict through the runner's
standard path (``ServingAnchor`` with ``as_of=T``, inputs known by T), at every scheduled
issue time T of the window, and the output contract's scorer scores them against the
final actual load. Nothing a model carries about its own evaluation is trusted.

- **Window** (``evaluation_window``): issue times later than the later of both training
  cutoffs, in the ``GATE_WINDOW`` ending at ``as_of``, whose first target hour already
  has actual load. Each origin is predicted as serving predicts it: from its
  ``ServingAnchor``, for the contract's maximum horizon. Lead hours count from the issue
  time's hour, so an anchor behind that hour leaves the last lead hours unserved. An
  origin without an anchor serving accepts, for want of load or because it is stale, is
  refused for both sides and asks for no pairs. Every served lead hour needs pairs on
  ``MIN_PAIR_DAYS`` calendar days of the origins the opponent was admitted at (every one
  with an anchor for the naive baseline), or the verdict is ``inconclusive``: too little
  data never fails a candidate. What pairs up is the contract's to say
  (``ScoredOn.pair_days``); the anomaly flag has no lead hours, only origins to cover.
- **Common origins and availability**: in a window long enough, a candidate admitted
  at fewer origins than its opponent fails. The core metric is computed only on origins
  both models were admitted at by the prediction input gate; too few days of pairs
  from either model on them is ``inconclusive``. ``pair_sufficiency`` decides both
  pair checks.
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
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from shiro_mlops.contracts.output_contracts import (
    ORIGIN_COL,
    OriginPredictions,
    OutputContract,
    Score,
    ScoredOn,
    get_output_contract,
)
from shiro_mlops.contracts.task_type import PredictionData, TaskModel
from shiro_mlops.core.constants import DATETIME_COL, LOAD_MW_COL
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import (
    GateVerdict,
    GateVerdictStore,
    RecordedGateVerdict,
    Verdict,
)
from shiro_mlops.data.hourly_actual_load import ONE_HOUR, floor_to_hour
from shiro_mlops.ml_tasks.artifact import DeclaredModel, ServingInputs, serving_inputs
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.prediction_inputs import TaskUnavailableError
from shiro_mlops.ml_tasks.runner import (
    VALIDATION_WINDOW,
    PreparedInputs,
    ServingAnchor,
    TaskRuntime,
    predict_prepared,
)

GATE_WINDOW = VALIDATION_WINDOW
"""The gate scores the latest days platform training holds out for validation (ADR-0020 §2.3)."""
MIN_PAIR_DAYS = 7
"""Every lead hour needs scored pairs on this many calendar days, or the verdict is inconclusive."""
ISSUE_MINUTE = 15
"""Minute past each hour forecasts are issued at; each opted-in task's issuing schedule
runs on it, and gate origins and standard backtest origins (``lab/backtest.py``) simulate it."""
_ISSUE_OFFSET = pd.Timedelta(minutes=ISSUE_MINUTE)


@dataclass(frozen=True)
class Contender:
    """A model in the gate, named by the SHA-256 of its artifact directory."""

    sha256: str
    model: DeclaredModel


@dataclass(frozen=True)
class RejectedOrigin:
    """An issue time refused by ``ServingAnchor`` or the prediction input gate, and why."""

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


@dataclass(frozen=True)
class WinRule:
    """How a candidate's core metric must compare with its opponent's to win (ADR-0020 §2.3).

    A platform training result (``provenance`` platform) wins within the relative
    ``tolerance``, ties included; a hand-off wins only when strictly better.
    """

    provenance: Provenance
    higher_is_better: bool
    tolerance: float

    def compare(self, ours: float, theirs: float) -> Judgement:
        if self.provenance is Provenance.HANDOFF:
            better = ours > theirs if self.higher_is_better else ours < theirs
            return Judgement(
                Verdict.PASSED if better else Verdict.FAILED,
                f"candidate {ours:.6g} {'is' if better else 'is not'} strictly better than "
                f"{theirs:.6g}",
            )
        if self.higher_is_better:
            bound = theirs * (1.0 - self.tolerance)
            within = ours >= bound
        else:
            bound = theirs * (1.0 + self.tolerance)
            within = ours <= bound
        return Judgement(
            Verdict.PASSED if within else Verdict.FAILED,
            f"candidate {ours:.6g} {'within' if within else 'beyond'} the "
            f"{'lower' if self.higher_is_better else 'upper'} bound {bound:.6g} "
            f"(opponent {theirs:.6g}, tolerance {self.tolerance:g})",
        )


def judge(
    candidate: Standing,
    opponent: Standing,
    rule: WinRule,
    *,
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
    ``rule`` compares the core metrics.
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
    return rule.compare(candidate.core_metric, opponent.core_metric)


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


@dataclass(frozen=True)
class PairSufficiency:
    """The two pair checks ``judge`` takes: on the window itself, then on the common origins."""

    enough_window: bool
    enough_pairs: bool


def pair_sufficiency(
    contract: OutputContract[Any],
    last_leads: Mapping[pd.Timestamp, int],
    candidate: Mapping[pd.Timestamp, pd.DataFrame],
    opponent: Mapping[pd.Timestamp, pd.DataFrame] | None,
    actual: pd.DataFrame,
) -> PairSufficiency:
    """Whether the window, and then the common origins, hold enough pairs to judge ``contract`` on.

    ``last_leads`` holds the hour of every origin serving can predict at, with the last
    lead hour it reaches from there. ``candidate`` and ``opponent`` hold what each side
    predicted at the origins it was admitted at, a subset of those. The window is judged
    on what the opponent predicted; the naive baseline (``None``), never refused, predicts
    all that serving reaches.
    """
    scored_on = contract.scored_on
    if opponent is None:
        in_window, sides = scored_on.naive_reach(last_leads), [candidate]
    else:
        in_window, sides = opponent, [candidate, opponent]
    common = _common_origins(sides)

    def enough(predicted: Mapping[pd.Timestamp, pd.DataFrame], origins: Set[pd.Timestamp]) -> bool:
        leads = {hour: lead for hour, lead in last_leads.items() if hour in origins}
        if not leads:
            return False
        return bool((scored_on.pair_days(predicted, leads, actual) >= MIN_PAIR_DAYS).all())

    return PairSufficiency(
        enough_window=enough(in_window, in_window.keys()),
        enough_pairs=all(enough(predicted, common) for predicted in sides),
    )


def _common_origins(sides: Sequence[Mapping[pd.Timestamp, pd.DataFrame]]) -> set[pd.Timestamp]:
    """The origin hours every side predicted at."""
    return set.intersection(*(set(predicted) for predicted in sides))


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


def evaluate_gate(match: GateMatch, runtime: TaskRuntime) -> GateEvaluation:
    """Score the match's candidate and opponent on the window ending at its ``as_of``, and judge.

    Writes nothing; ``gate_candidate`` records the verdict.
    """
    task, candidate, opponent = match.task, match.candidate, match.opponent
    provenance, as_of = match.provenance, match.as_of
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
    scored_on = contract.scored_on
    anchors = {origin: _serving_anchor(task, runtime, origin) for origin in origins}
    runs = _predict_at_origins(sides, anchors, scored_on, last_actual)
    common = _common_origins([run.predicted for run in runs])
    scores = [scored_on.score(run, common, actual) for run in runs]
    naive = scored_on.naive_score(runs[0], common, actual)
    opponent_standing = (
        Standing(naive.core_metric)
        if opponent is None
        else Standing(scores[1].core_metric, len(runs[1].predicted), scores[1].qualified)
    )
    tolerance = task.gate.tolerance if provenance is Provenance.PLATFORM else None
    pairs = pair_sufficiency(
        contract,
        _last_leads(anchors, contract.max_horizon_hours),
        candidate=runs[0].predicted,
        opponent=None if opponent is None else runs[1].predicted,
        actual=actual,
    )
    judgement = judge(
        Standing(scores[0].core_metric, len(runs[0].predicted), scores[0].qualified),
        opponent_standing,
        WinRule(provenance, contract.higher_is_better, task.gate.tolerance),
        enough_window=pairs.enough_window,
        enough_pairs=pairs.enough_pairs,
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


GateScoring = Callable[[GateMatch, TaskRuntime], GateEvaluation]
"""Scores a match and judges it, writing nothing; ``evaluate_gate`` is the platform's."""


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


def gate_candidate(
    match: GateMatch,
    runtime: TaskRuntime,
    verdicts: GateVerdictStore,
    *,
    clock: Callable[[], datetime] = taiwan_now,
    evaluate: GateScoring = evaluate_gate,
) -> GateOutcome:
    """The standing verdict on the match's candidate against its opponent, evaluating if needed.

    A ``failed`` verdict, or a ``passed`` one against the same opponent and scorer
    version, is returned without evaluating. Otherwise, ``inconclusive`` included, the
    candidate is evaluated with ``evaluate`` and the new verdict appended, stamped by ``clock``.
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
    evaluation = evaluate(match, runtime)
    recorded = verdicts.append(evaluation.to_verdict(task.task_id, evaluated_at=clock()))
    return GateOutcome(recorded=recorded, evaluated=True)


@dataclass(frozen=True)
class _Run(OriginPredictions):
    """One model's predictions at each admitted origin, and the origins it was refused at."""

    rejected: tuple[RejectedOrigin, ...] = ()


def _predict_at_origins(
    sides: Sequence[Contender],
    anchors: Mapping[pd.Timestamp, ServingAnchor | TaskUnavailableError],
    scored_on: ScoredOn,
    last_actual: pd.Timestamp | None,
) -> list[_Run]:
    """Each side's predictions at every origin through the runner's standard path.

    Sides declaring the same inputs share one read of them per origin. A refused origin is
    recorded with the runner's reason, for both sides when ``ServingAnchor`` refuses it.
    """
    injections = scored_on.injections
    predicted: list[dict[pd.Timestamp, pd.DataFrame]] = [{} for _ in sides]
    injected: list[dict[pd.Timestamp, dict[str, pd.DataFrame]]] = [{} for _ in sides]
    rejected: list[list[RejectedOrigin]] = [[] for _ in sides]
    for origin, at in anchors.items():
        assert last_actual is not None, "an origin in the window implies actual load"
        hour = origin.floor("h")
        prepared: dict[ServingInputs, PreparedInputs | TaskUnavailableError] = {}
        for index, side in enumerate(sides):
            inputs = serving_inputs(side.model)
            try:
                if isinstance(at, TaskUnavailableError):
                    raise at
                if inputs not in prepared:
                    horizon = scored_on.horizon_hours(at.hours_through(last_actual))
                    prepared[inputs] = _prepare(at, inputs, horizon)
                found = prepared[inputs]
                if isinstance(found, TaskUnavailableError):
                    raise found
                clean = _labelled(side.model, found, hour)
                with_injections = {
                    name: _labelled(_with_injected_load(side.model, inject), found, hour)
                    for name, inject in injections.items()
                }
            except TaskUnavailableError as error:
                rejected[index].append(RejectedOrigin(origin.to_pydatetime(), str(error)))
                continue
            predicted[index][hour] = clean
            injected[index][hour] = with_injections
    return [
        _Run(by_origin, by_injection, tuple(refused))
        for by_origin, by_injection, refused in zip(predicted, injected, rejected, strict=True)
    ]


def _serving_anchor(
    task: TaskDefinition, runtime: TaskRuntime, origin: pd.Timestamp
) -> ServingAnchor | TaskUnavailableError:
    """Where serving predicts from at ``origin``, or its refusal, the same for every side."""
    try:
        return ServingAnchor.resolve(task, runtime, as_of=origin.to_pydatetime())
    except TaskUnavailableError as error:
        return error


def _last_leads(
    anchors: Mapping[pd.Timestamp, ServingAnchor | TaskUnavailableError], max_horizon_hours: int
) -> dict[pd.Timestamp, int]:
    """The last lead hour serving reaches from each origin's hour, without the refused origins."""
    return {
        origin.floor("h"): at.last_lead_hour(max_horizon_hours)
        for origin, at in anchors.items()
        if isinstance(at, ServingAnchor)
    }


def _prepare(
    at: ServingAnchor, inputs: ServingInputs, horizon: int
) -> PreparedInputs | TaskUnavailableError:
    try:
        return at.prepare(inputs, horizon_hours=horizon)
    except TaskUnavailableError as error:
        return error


def _labelled(model: DeclaredModel, prepared: PreparedInputs, hour: pd.Timestamp) -> pd.DataFrame:
    return predict_prepared(model, prepared).predictions.assign(**{ORIGIN_COL: hour})


@dataclass(frozen=True)
class _InjectedLoad:
    """Predicts on the load history ``inject`` returns; never saved."""

    model: TaskModel
    inject: Callable[[pd.DataFrame], pd.DataFrame]

    def predict(self, data: PredictionData) -> pd.DataFrame:
        return self.model.predict(
            dataclasses.replace(data, load_history=self.inject(data.load_history))
        )

    def save(self, directory: Path) -> None:
        raise TypeError("A model with injected load is never saved")


def _with_injected_load(
    model: DeclaredModel, inject: Callable[[pd.DataFrame], pd.DataFrame]
) -> DeclaredModel:
    return DeclaredModel(_InjectedLoad(model.model, inject), model.declaration)
