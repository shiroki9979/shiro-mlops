"""Output contracts (ADR-0019 §2.4): what an ML task promises downstream, whatever the task type.

Each contract names the fields one predicted hour carries with their units and
meaning, the horizon it commits to, its label definition, its scorer with the
core metric and the naive baseline, and the health rule monitoring applies to the
thresholds in the task definition's ``[health]``. Every model of one ML task is
scored and judged by the same contract, so comparisons never depend on the task
type that produced the model. Task types only declare which contracts they can
produce (``TaskType.output_contracts``).

Scorers take predictions as frames with ``origin`` (the simulated issue time),
``datetime`` (the target hour) and the contract's fields, beside actual load as
``datetime`` + ``load_mw``. A score whose core metric cannot be computed in the
window is ``None``; the evaluation gate reads that as inconclusive.

Like task types, this module never reads storage (tests/unit/test_task_type_import_boundary.py).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from types import MappingProxyType
from typing import Any, ClassVar, Protocol, TypeVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat
from sklearn.metrics import f1_score, precision_score, recall_score

# WHY-NOT(PREDICTION_COL): 欄名屬於負載曲線契約；此處重新匯出，沿用既有的匯入路徑。
from shiro_mlops.contracts.load_curve import PREDICTION_COL as PREDICTION_COL
from shiro_mlops.core.constants import DATETIME_COL, HOURS_PER_DAY, LOAD_MW_COL, MAX_HORIZON_HOURS
from shiro_mlops.models.evaluator import mean_absolute_percentage_error

ORIGIN_COL = "origin"
LEAD_HOURS_COL = "lead_hours"
_ONE_HOUR = pd.Timedelta(hours=1)
H = TypeVar("H", bound=BaseModel)


class HealthStatus(StrEnum):
    """Monitoring verdict on a model."""

    HEALTHY = "HEALTHY"
    WARNING = "WARNING"


@dataclass(frozen=True)
class HealthAssessment:
    """A monitoring verdict with the metric and threshold that decided it."""

    status: HealthStatus
    reason: str


@dataclass(frozen=True)
class Score:
    """One model's score on one evaluation window under one contract's scorer.

    ``core_metric`` is ``None`` when the window cannot support it (no pairs, or no
    high-load hour to recall); ``qualified`` is ``False`` when the model misses a
    necessary condition the contract sets before comparing core metrics.
    ``metrics`` holds the diagnostics behind the core metric.
    """

    core_metric: float | None
    qualified: bool = True
    metrics: Mapping[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class OriginPredictions:
    """One model's predictions at each origin it was admitted at, keyed by the origin's hour.

    ``injected`` holds, for each of the contract's ``ScoredOn.injections``, what the model
    predicts at that origin on load history carrying it.
    """

    predicted: Mapping[pd.Timestamp, pd.DataFrame]
    injected: Mapping[pd.Timestamp, Mapping[str, pd.DataFrame]] = field(default_factory=dict)


class ScoredOn(Protocol):
    """What a contract's scorer compares: how to predict for it, what pairs up, and the scores.

    The evaluation gate asks only this of a contract, so a contract comparing something new
    brings its own implementation and leaves the gate alone. How many days of pairs are
    enough, and which origins are common, is the gate's to decide.
    """

    @property
    def injections(self) -> Mapping[str, Callable[[pd.DataFrame], pd.DataFrame]]:
        """The changes to the load history each model also predicts under, by name."""
        ...

    def horizon_hours(self, hours_with_load: int) -> int:
        """How many hours to predict from a load anchor followed by ``hours_with_load`` hours of load."""
        ...

    def naive_reach(
        self, last_leads: Mapping[pd.Timestamp, int]
    ) -> Mapping[pd.Timestamp, pd.DataFrame]:
        """The hours the naive baseline predicts at every origin of ``last_leads``."""
        ...

    def pair_days(
        self,
        predicted: Mapping[pd.Timestamp, pd.DataFrame],
        last_leads: Mapping[pd.Timestamp, int],
        actual_load: pd.DataFrame,
    ) -> pd.Series:
        """On how many dates the origins of ``last_leads`` pair up, for each thing that must.

        ``last_leads`` holds the last lead hour serving reaches from each origin's hour.
        Without any origin nothing may have to pair up, so the answer can be empty; the
        caller decides what that means.
        """
        ...

    def score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        """The model's score on ``origins``."""
        ...

    def naive_score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        """The naive baseline's score on what ``predictions`` holds at ``origins``."""
        ...


class _ForecastContract(Protocol):
    """A contract scoring forecasts (``origin``, ``datetime``) against actual load."""

    @property
    def max_horizon_hours(self) -> int: ...

    def score(self, predictions: pd.DataFrame, actual_load: pd.DataFrame) -> Score: ...

    def naive_baseline(self, pairs: pd.DataFrame, actual_load: pd.DataFrame) -> pd.DataFrame: ...


@dataclass(frozen=True)
class ForecastPairs:
    """Each lead hour's prediction against the actual load of its target hour.

    Lead hours count from the origin's hour. Serving predicts the contract's maximum
    horizon from the load anchor, so an anchor behind the origin's hour leaves the last
    lead hours unserved; no pairs are asked for there.
    """

    contract: _ForecastContract

    @property
    def injections(self) -> Mapping[str, Callable[[pd.DataFrame], pd.DataFrame]]:
        return {}

    def horizon_hours(self, hours_with_load: int) -> int:
        return min(self.contract.max_horizon_hours, hours_with_load)

    def naive_reach(
        self, last_leads: Mapping[pd.Timestamp, int]
    ) -> Mapping[pd.Timestamp, pd.DataFrame]:
        return {
            hour: pd.DataFrame(
                {
                    ORIGIN_COL: hour,
                    DATETIME_COL: pd.date_range(
                        hour + _ONE_HOUR, periods=max(last_lead, 0), freq="h"
                    ),
                }
            )
            for hour, last_lead in last_leads.items()
        }

    def pair_days(
        self,
        predicted: Mapping[pd.Timestamp, pd.DataFrame],
        last_leads: Mapping[pd.Timestamp, int],
        actual_load: pd.DataFrame,
    ) -> pd.Series:
        """One entry for each lead hour from 1 to the furthest in ``last_leads``."""
        pairs = _scorable_pairs(
            _frames(predicted, last_leads.keys()), actual_load, self.contract.max_horizon_hours
        )
        dates = pd.to_datetime(pairs[ORIGIN_COL]).dt.normalize()
        days = dates.groupby(pairs[LEAD_HOURS_COL]).nunique()
        return days.reindex(range(1, max(last_leads.values(), default=0) + 1), fill_value=0)

    def score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        return self.contract.score(_frames(predictions.predicted, origins), actual_load)

    def naive_score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        pairs = _frames(predictions.predicted, origins)
        if pairs.empty:
            return Score(core_metric=None)
        naive = self.contract.naive_baseline(pairs[[ORIGIN_COL, DATETIME_COL]], actual_load)
        return self.contract.score(naive, actual_load)


@dataclass(frozen=True)
class InjectedWindows:
    """The newest window at each origin, clean and with each ``SyntheticAnomaly`` injected."""

    contract: AnomalyFlag

    @property
    def injections(self) -> Mapping[str, Callable[[pd.DataFrame], pd.DataFrame]]:
        return {kind: partial(self.contract.inject, kind=kind) for kind in SyntheticAnomaly}

    def horizon_hours(self, hours_with_load: int) -> int:
        return 1

    def naive_reach(
        self, last_leads: Mapping[pd.Timestamp, int]
    ) -> Mapping[pd.Timestamp, pd.DataFrame]:
        return {hour: pd.DataFrame({ORIGIN_COL: [hour]}) for hour in last_leads}

    def pair_days(
        self,
        predicted: Mapping[pd.Timestamp, pd.DataFrame],
        last_leads: Mapping[pd.Timestamp, int],
        actual_load: pd.DataFrame,
    ) -> pd.Series:
        """One entry: each origin predicted at scores one window, which needs no actual load."""
        return pd.Series([len({hour.date() for hour in last_leads if hour in predicted})])

    def score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        injected = predictions.injected
        return self.contract.score(
            _frames(predictions.predicted, origins),
            {
                kind: _frames({origin: injected[origin][kind] for origin in injected}, origins)
                for kind in SyntheticAnomaly
            },
        )

    def naive_score(
        self,
        predictions: OriginPredictions,
        origins: Set[pd.Timestamp],
        actual_load: pd.DataFrame,
    ) -> Score:
        never = self.contract.naive_baseline(_frames(predictions.predicted, origins))
        return self.contract.score(never, dict.fromkeys(SyntheticAnomaly, never))


class OutputContract(Protocol[H]):
    """What every output contract defines beside its own scorer and naive baseline.

    ``scorer_version`` goes up whenever the scorer's definition changes, so gate
    verdicts reached under an older version count as stale. ``scored_on`` is how the
    evaluation gate reaches the scorer and the naive baseline.
    """

    name: ClassVar[str]
    item: ClassVar[type[BaseModel]]
    max_horizon_hours: ClassVar[int]
    core_metric: ClassVar[str]
    higher_is_better: ClassVar[bool]
    scorer_version: ClassVar[int]
    health_model: ClassVar[type[H]]

    @property
    def scored_on(self) -> ScoredOn: ...

    def assess_health(self, thresholds: H, metrics: Mapping[str, float]) -> HealthAssessment: ...


class LoadCurveItem(BaseModel):
    """One forecast hour of the load curve: hourly actual load predicted for that hour."""

    datetime: str = Field(description="Target hour, Taiwan local time (YYYY-MM-DD HH:MM:SS)")
    predicted_load_mw: float = Field(description="Predicted hourly actual load in MW")


class LoadCurveHealth(BaseModel):
    """Monitoring thresholds read from the task definition's ``[health]`` table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_mape: PositiveFloat


class LoadCurve:
    """Hourly load for every hour of the horizon after the load anchor."""

    name: ClassVar[str] = "load_curve"
    item: ClassVar[type[BaseModel]] = LoadCurveItem
    max_horizon_hours: ClassVar[int] = MAX_HORIZON_HOURS
    core_metric: ClassVar[str] = "mape"
    higher_is_better: ClassVar[bool] = False
    scorer_version: ClassVar[int] = 1
    health_model: ClassVar[type[LoadCurveHealth]] = LoadCurveHealth
    naive_lag_hours: ClassVar[int] = MAX_HORIZON_HOURS

    @property
    def scored_on(self) -> ScoredOn:
        return ForecastPairs(self)

    def score(self, predictions: pd.DataFrame, actual_load: pd.DataFrame) -> Score:
        """MAPE (%) per lead hour 1..168, then their equal-weight mean, so no lead dominates."""
        pairs = _scorable_pairs(predictions, actual_load, self.max_horizon_hours)
        by_lead = {
            f"mape_lead_{lead}": mean_absolute_percentage_error(
                rows[LOAD_MW_COL].to_numpy(), rows[PREDICTION_COL].to_numpy()
            )
            for lead, rows in pairs.groupby(LEAD_HOURS_COL, sort=True)
        }
        core = float(np.mean(list(by_lead.values()))) if by_lead else None
        return Score(core_metric=core, metrics=by_lead)

    def naive_baseline(self, pairs: pd.DataFrame, actual_load: pd.DataFrame) -> pd.DataFrame:
        """The actual load 168 hours before each target; pairs without that load are dropped."""
        load = _load_by_hour(actual_load)
        week_ago = pd.DatetimeIndex(pairs[DATETIME_COL]) - pd.Timedelta(hours=self.naive_lag_hours)
        naive = pairs[[ORIGIN_COL, DATETIME_COL]].copy()
        naive[PREDICTION_COL] = load.reindex(week_ago).to_numpy()
        return naive.dropna(subset=[PREDICTION_COL]).reset_index(drop=True)

    def assess_health(
        self, thresholds: LoadCurveHealth, metrics: Mapping[str, float]
    ) -> HealthAssessment:
        """Healthy while MAPE stays below ``max_mape``; a missing MAPE warns."""
        metric = self.core_metric
        if metric not in metrics:
            return HealthAssessment(
                HealthStatus.WARNING,
                f"No {metric} metric to compare with max_mape={thresholds.max_mape}",
            )
        mape = float(metrics[metric])
        if mape < thresholds.max_mape:
            return HealthAssessment(
                HealthStatus.HEALTHY, f"{metric}={mape:.4g} < max_mape={thresholds.max_mape}"
            )
        return HealthAssessment(
            HealthStatus.WARNING, f"{metric}={mape:.4g} >= max_mape={thresholds.max_mape}"
        )


@dataclass(frozen=True)
class HighLoadThreshold:
    """高負載門檻 (GLOSSARY): a quantile of the actual load over the days ending at the anchor.

    The label definition belongs to the contract, so changing it is a breaking change.
    """

    window_days: int
    quantile: float

    @property
    def window_hours(self) -> int:
        return self.window_days * HOURS_PER_DAY

    def thresholds(self, load: pd.Series) -> pd.Series:
        """The threshold at each hour of ``load``, from the window ``(hour - window, hour]``.

        ``load`` is indexed by hour. Hours whose window holds fewer than
        ``window_hours`` load hours get no threshold, never a guess.
        """
        window = load.sort_index().rolling(f"{self.window_hours}h")
        covered = window.count() >= self.window_hours
        return window.quantile(self.quantile).where(covered)


class HighLoadAlertItem(BaseModel):
    """One alert hour: whether load will exceed the high-load threshold, with its probability."""

    datetime: str = Field(description="Target hour, Taiwan local time (YYYY-MM-DD HH:MM:SS)")
    is_high_load: bool = Field(description="Verdict: the target hour exceeds threshold_mw")
    probability: float = Field(description="Probability that the target hour is high load")
    threshold_mw: float = Field(
        description="High-load threshold in MW at the load anchor: P90 of the 28 days ending there"
    )


class HighLoadAlertHealth(BaseModel):
    """Monitoring floors read from the task definition's ``[health]`` table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_precision: float = Field(ge=0.0, le=1.0)
    min_recall: float = Field(ge=0.0, le=1.0)
    min_f1: float = Field(ge=0.0, le=1.0)


ALERT_METRIC_NAMES = ("precision", "recall", "f1")


class HighLoadAlert:
    """Whether each hour of the horizon will exceed the high-load threshold at the anchor."""

    name: ClassVar[str] = "high_load_alert"
    item: ClassVar[type[BaseModel]] = HighLoadAlertItem
    max_horizon_hours: ClassVar[int] = MAX_HORIZON_HOURS
    core_metric: ClassVar[str] = "f1"
    higher_is_better: ClassVar[bool] = True
    scorer_version: ClassVar[int] = 2
    health_model: ClassVar[type[HighLoadAlertHealth]] = HighLoadAlertHealth
    label: ClassVar[HighLoadThreshold] = HighLoadThreshold(window_days=28, quantile=0.9)
    naive_lag_hours: ClassVar[int] = MAX_HORIZON_HOURS

    @property
    def scored_on(self) -> ScoredOn:
        return ForecastPairs(self)

    def labels(self, pairs: pd.DataFrame, actual_load: pd.DataFrame) -> pd.DataFrame:
        """Each pair's threshold at its origin and whether its target's actual load exceeds it.

        Pairs without a threshold at the origin or without actual load at the target
        get no label and are dropped.
        """
        load = _load_by_hour(actual_load)
        labelled = pairs.assign(
            threshold_mw=self._thresholds_at(load, pairs[ORIGIN_COL]),
            actual_load_mw=load.reindex(pd.DatetimeIndex(pairs[DATETIME_COL])).to_numpy(),
        ).dropna(subset=["threshold_mw", "actual_load_mw"])
        return labelled.assign(
            label=labelled["actual_load_mw"] > labelled["threshold_mw"]
        ).reset_index(drop=True)

    def score(self, predictions: pd.DataFrame, actual_load: pd.DataFrame) -> Score:
        """F1 of the verdicts (never the probabilities) at lead hours 1..168 against the labels."""
        scorable = _scorable_pairs(predictions, actual_load, self.max_horizon_hours)
        labelled = self.labels(scorable, actual_load)
        actual = labelled["label"].astype(bool).to_numpy()
        if not actual.any():
            return Score(core_metric=None, metrics={"pairs": float(len(labelled))})
        verdicts = labelled["is_high_load"].astype(bool).to_numpy()
        metrics = {
            "precision": float(precision_score(actual, verdicts, zero_division=0)),
            "recall": float(recall_score(actual, verdicts, zero_division=0)),
            "f1": float(f1_score(actual, verdicts, zero_division=0)),
            "pairs": float(len(labelled)),
        }
        return Score(core_metric=metrics["f1"], metrics=metrics)

    def naive_baseline(self, pairs: pd.DataFrame, actual_load: pd.DataFrame) -> pd.DataFrame:
        """Whether the hour one week before the target exceeded the threshold at the origin."""
        load = _load_by_hour(actual_load)
        week_ago = pd.DatetimeIndex(pairs[DATETIME_COL]) - pd.Timedelta(hours=self.naive_lag_hours)
        naive = (
            pairs[[ORIGIN_COL, DATETIME_COL]]
            .assign(
                threshold_mw=self._thresholds_at(load, pairs[ORIGIN_COL]),
                _week_ago=load.reindex(week_ago).to_numpy(),
            )
            .dropna(subset=["threshold_mw", "_week_ago"])
        )
        is_high_load = naive["_week_ago"] > naive["threshold_mw"]
        return (
            naive.assign(is_high_load=is_high_load, probability=is_high_load.astype(float))
            .drop(columns="_week_ago")
            .reset_index(drop=True)
        )

    def assess_health(
        self, thresholds: HighLoadAlertHealth, metrics: Mapping[str, float]
    ) -> HealthAssessment:
        """Healthy only while every metric reaches its floor; a missing metric warns."""
        verdicts = []
        for metric in ALERT_METRIC_NAMES:
            floor = getattr(thresholds, f"min_{metric}")
            if metric not in metrics:
                return HealthAssessment(
                    HealthStatus.WARNING, f"No {metric} metric to compare with min_{metric}={floor}"
                )
            value = float(metrics[metric])
            if value < floor:
                return HealthAssessment(
                    HealthStatus.WARNING, f"{metric}={value:.4g} < min_{metric}={floor}"
                )
            verdicts.append(f"{metric}={value:.4g} >= min_{metric}={floor}")
        return HealthAssessment(HealthStatus.HEALTHY, "; ".join(verdicts))

    def _thresholds_at(self, load: pd.Series, origins: pd.Series) -> np.ndarray:
        return self.label.thresholds(load).reindex(pd.DatetimeIndex(origins)).to_numpy()


class AnomalyFlagItem(BaseModel):
    """One scored window, reported at its end hour."""

    datetime: str = Field(description="End hour of the scored window, Taiwan local time")
    anomaly_score: float = Field(description="Anomaly score of the window; higher is stranger")
    is_anomaly: bool = Field(description="Verdict: anomaly_score exceeds threshold")
    threshold: float = Field(description="Decision threshold on anomaly_score")


class AnomalyFlagHealth(BaseModel):
    """Monitoring thresholds read from the task definition's ``[health]`` table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_recall: float = Field(gt=0.0, le=1.0)
    max_false_positive_rate: float = Field(ge=0.0, lt=1.0)


class SyntheticAnomaly(StrEnum):
    """The synthetic anomalies the anomaly flag contract injects (``AnomalyFlag.inject``)."""

    SUDDEN_DROP = "sudden_drop"
    PATTERN_SWAP = "pattern_swap"
    LEVEL_SHIFT = "level_shift"


RECALL_METRIC = "recall"
FALSE_POSITIVE_RATE_METRIC = "false_positive_rate"


class AnomalyFlag:
    """Whether each scored window's load shape is anomalous for its conditions (GLOSSARY)."""

    name: ClassVar[str] = "anomaly_flag"
    item: ClassVar[type[BaseModel]] = AnomalyFlagItem
    max_horizon_hours: ClassVar[int] = MAX_HORIZON_HOURS
    core_metric: ClassVar[str] = RECALL_METRIC
    higher_is_better: ClassVar[bool] = True
    scorer_version: ClassVar[int] = 1
    health_model: ClassVar[type[AnomalyFlagHealth]] = AnomalyFlagHealth
    max_false_positive_rate: ClassVar[float] = 0.05
    injection_hours: ClassVar[int] = HOURS_PER_DAY
    sudden_drop_hours: ClassVar[int] = 6
    sudden_drop_fraction: ClassVar[float] = 0.2
    level_shift_fraction: ClassVar[float] = 0.1

    @property
    def scored_on(self) -> ScoredOn:
        return InjectedWindows(self)

    def inject(self, load_history: pd.DataFrame, kind: str) -> pd.DataFrame:
        """``load_history`` with one synthetic anomaly in the ``injection_hours`` ending at its last hour.

        How the evaluation gate makes injected windows for any model of this contract:
        ``sudden_drop`` cuts the last ``sudden_drop_hours`` by ``sudden_drop_fraction``
        (a large outage); ``pattern_swap`` rotates the last day by half a day (night-time
        demand at noon); ``level_shift`` raises the last day by ``level_shift_fraction``.
        """
        try:
            anomaly = SyntheticAnomaly(kind)
        except ValueError:
            known = [str(known) for known in SyntheticAnomaly]
            raise ValueError(f"unknown synthetic anomaly {kind!r}; known: {known}") from None
        ordered = load_history.sort_values(DATETIME_COL, ignore_index=True)
        load = ordered[LOAD_MW_COL].to_numpy(dtype=float).copy()
        day = slice(max(len(load) - self.injection_hours, 0), len(load))
        if anomaly is SyntheticAnomaly.SUDDEN_DROP:
            load[len(load) - self.sudden_drop_hours :] *= 1.0 - self.sudden_drop_fraction
        elif anomaly is SyntheticAnomaly.PATTERN_SWAP:
            load[day] = np.roll(load[day], self.injection_hours // 2)
        else:
            load[day] *= 1.0 + self.level_shift_fraction
        return ordered.assign(**{LOAD_MW_COL: load})

    def score(self, clean: pd.DataFrame, injected: Mapping[str, pd.DataFrame]) -> Score:
        """Mean recall over the three synthetic anomalies, qualified only within the false-alarm cap.

        ``clean`` holds the verdicts (``is_anomaly``) on clean windows; ``injected``
        holds, per synthetic anomaly kind, the verdicts on the same windows with that
        anomaly injected. A model above ``max_false_positive_rate`` is not qualified.
        """
        missing = [kind for kind in SyntheticAnomaly if kind not in injected]
        if missing:
            raise ValueError(f"Missing verdicts for synthetic anomalies: {missing}")
        if clean.empty or any(injected[kind].empty for kind in SyntheticAnomaly):
            return Score(core_metric=None)
        recalls = {
            f"{RECALL_METRIC}_{kind}": _flagged_fraction(injected[kind])
            for kind in SyntheticAnomaly
        }
        false_positive_rate = _flagged_fraction(clean)
        recall = float(np.mean(list(recalls.values())))
        return Score(
            core_metric=recall,
            qualified=false_positive_rate <= self.max_false_positive_rate,
            metrics={
                FALSE_POSITIVE_RATE_METRIC: false_positive_rate,
                **recalls,
                RECALL_METRIC: recall,
            },
        )

    def naive_baseline(self, hours: pd.DataFrame) -> pd.DataFrame:
        """Never flag: a zero score under a zero threshold at every hour."""
        return pd.DataFrame(
            {
                DATETIME_COL: hours[DATETIME_COL].to_numpy(),
                "anomaly_score": 0.0,
                "is_anomaly": False,
                "threshold": 0.0,
            }
        )

    def assess_health(
        self, thresholds: AnomalyFlagHealth, metrics: Mapping[str, float]
    ) -> HealthAssessment:
        """Healthy while recall reaches ``min_recall`` and false positives stay within bounds."""
        limits = (
            f"min_recall={thresholds.min_recall}, "
            f"max_false_positive_rate={thresholds.max_false_positive_rate}"
        )
        missing = [m for m in (RECALL_METRIC, FALSE_POSITIVE_RATE_METRIC) if m not in metrics]
        if missing:
            return HealthAssessment(
                HealthStatus.WARNING, f"No {', '.join(missing)} metric to compare with {limits}"
            )
        recall = float(metrics[RECALL_METRIC])
        false_positive_rate = float(metrics[FALSE_POSITIVE_RATE_METRIC])
        observed = f"recall={recall:.4g}, false_positive_rate={false_positive_rate:.4g}"
        healthy = (
            recall >= thresholds.min_recall
            and false_positive_rate <= thresholds.max_false_positive_rate
        )
        status = HealthStatus.HEALTHY if healthy else HealthStatus.WARNING
        return HealthAssessment(status, f"{observed} against {limits}")


LOAD_CURVE = LoadCurve()
HIGH_LOAD_ALERT = HighLoadAlert()
ANOMALY_FLAG = AnomalyFlag()
OUTPUT_CONTRACTS: Mapping[str, OutputContract[Any]] = MappingProxyType(
    {contract.name: contract for contract in (LOAD_CURVE, HIGH_LOAD_ALERT, ANOMALY_FLAG)}
)


class UnknownOutputContractError(LookupError):
    """A task definition names an output contract that is not defined."""


def get_output_contract(name: str) -> OutputContract[Any]:
    """Return the output contract registered as ``name``."""
    try:
        return OUTPUT_CONTRACTS[name]
    except KeyError:
        raise UnknownOutputContractError(
            f"Unknown output contract {name!r}; defined output contracts: {sorted(OUTPUT_CONTRACTS)}"
        ) from None


def _load_by_hour(actual_load: pd.DataFrame) -> pd.Series:
    """Actual load indexed by hour; when an hour repeats, the last row stands."""
    hours = pd.DatetimeIndex(pd.to_datetime(actual_load[DATETIME_COL]))
    load = pd.Series(actual_load[LOAD_MW_COL].to_numpy(dtype=float), index=hours)
    return load[~load.index.duplicated(keep="last")].sort_index()


def _scorable_pairs(
    predictions: pd.DataFrame, actual_load: pd.DataFrame, max_lead_hours: int
) -> pd.DataFrame:
    """Pairs with actual load at the target and a lead within ``1..max_lead_hours``."""
    targets = pd.DatetimeIndex(pd.to_datetime(predictions[DATETIME_COL]))
    lead = (targets - pd.DatetimeIndex(pd.to_datetime(predictions[ORIGIN_COL]))) // _ONE_HOUR
    pairs = predictions.assign(
        **{
            LEAD_HOURS_COL: np.asarray(lead),
            LOAD_MW_COL: _load_by_hour(actual_load).reindex(targets).to_numpy(),
        }
    )
    in_range = pairs[LEAD_HOURS_COL].between(1, max_lead_hours)
    return pairs[in_range].dropna(subset=[LOAD_MW_COL])


def _frames(
    by_origin: Mapping[pd.Timestamp, pd.DataFrame], origins: Set[pd.Timestamp]
) -> pd.DataFrame:
    """The frames at ``origins`` in one, oldest origin first."""
    frames = [frame for origin, frame in sorted(by_origin.items()) if origin in origins]
    if not frames:
        return pd.DataFrame(columns=[ORIGIN_COL, DATETIME_COL])
    return pd.concat(frames, ignore_index=True)


def _flagged_fraction(verdicts: pd.DataFrame) -> float:
    return float(verdicts["is_anomaly"].astype(bool).mean())
