"""What each kind of contract compares (``ScoredOn``), as the evaluation gate asks for it.

Expected values are worked by hand from docs/reference/ml-tasks.md §5 and §8.1; the scorers
themselves are tested in tests/unit/test_output_contracts.py.
"""

import pandas as pd
import pytest

from shiro_mlops.contracts.output_contracts import (
    ANOMALY_FLAG,
    HIGH_LOAD_ALERT,
    LOAD_CURVE,
    ORIGIN_COL,
    OriginPredictions,
    OutputContract,
)

T0 = pd.Timestamp("2026-09-01 00:00")
FORECAST_CONTRACTS = [
    pytest.param(LOAD_CURVE, id="load_curve"),
    pytest.param(HIGH_LOAD_ALERT, id="high_load_alert"),
]


def _at(hour: int) -> pd.Timestamp:
    return T0 + pd.Timedelta(hours=hour)


def _actual(values: list[float]) -> pd.DataFrame:
    """Actual load from ``T0`` on, one value an hour."""
    hours = pd.date_range(T0, periods=len(values), freq="h")
    return pd.DataFrame({"datetime": hours, "load_mw": values})


def _curve(origin: int, values: list[float]) -> pd.DataFrame:
    """A load curve predicted from ``origin``, one value for each lead hour from 1."""
    targets = pd.date_range(_at(origin + 1), periods=len(values), freq="h")
    return pd.DataFrame({"datetime": targets, "predicted_load_mw": values, ORIGIN_COL: _at(origin)})


@pytest.mark.parametrize("contract", FORECAST_CONTRACTS)
def test_a_forecast_is_asked_for_up_to_the_last_actual_load_within_168_hours(
    contract: OutputContract,
) -> None:
    assert contract.scored_on.horizon_hours(5) == 5
    assert contract.scored_on.horizon_hours(300) == 168
    assert not contract.scored_on.injections


def test_the_naive_forecast_reaches_every_lead_hour_serving_does() -> None:
    reach = LOAD_CURVE.scored_on.naive_reach({_at(0): 2, _at(24): 0, _at(48): -1})

    assert list(reach) == [_at(0), _at(24), _at(48)]
    assert reach[_at(0)]["datetime"].tolist() == [_at(1), _at(2)]
    assert reach[_at(0)][ORIGIN_COL].tolist() == [_at(0), _at(0)]
    assert reach[_at(24)].empty
    assert reach[_at(48)].empty


def test_forecast_pair_days_count_the_origin_dates_behind_every_served_lead_hour() -> None:
    """Origins at hours 0 and 1 share a date, hour 24 is the next; load is known through hour 26.

    Lead 1 pairs at all three, lead 2 likewise, lead 3 only from the first date, and
    lead 4, which serving reaches from hour 24, was predicted by nobody.
    """
    predicted = {_at(origin): _curve(origin, [1.0] * 3) for origin in (0, 1, 24)}

    days = LOAD_CURVE.scored_on.pair_days(
        predicted, {_at(0): 3, _at(1): 3, _at(24): 4}, _actual([1.0] * 27)
    )

    assert days.to_dict() == {1: 2, 2: 2, 3: 1, 4: 0}


def test_forecast_pair_days_leave_out_origins_not_asked_about() -> None:
    predicted = {_at(origin): _curve(origin, [1.0]) for origin in (0, 24)}

    days = LOAD_CURVE.scored_on.pair_days(predicted, {_at(24): 1}, _actual([1.0] * 48))

    assert days.to_dict() == {1: 1}


@pytest.mark.parametrize("contract", [LOAD_CURVE, HIGH_LOAD_ALERT, ANOMALY_FLAG])
def test_without_a_common_origin_nothing_pairs_up(contract: OutputContract) -> None:
    days = contract.scored_on.pair_days({_at(0): _curve(0, [1.0])}, {}, _actual([1.0] * 3))

    assert days.sum() == 0


def test_an_hour_whose_actual_load_is_missing_makes_no_pair_for_the_check_nor_the_scorer() -> None:
    predicted = {_at(0): _curve(0, [110.0, 1.0])}
    actual = _actual([100.0, 100.0, float("nan")])

    days = LOAD_CURVE.scored_on.pair_days(predicted, {_at(0): 2}, actual)
    score = LOAD_CURVE.scored_on.score(OriginPredictions(predicted), {_at(0)}, actual)

    assert days.to_dict() == {1: 1, 2: 0}
    assert score.metrics == {"mape_lead_1": pytest.approx(10.0)}


def test_a_forecast_is_scored_on_the_common_origins_only() -> None:
    predictions = OriginPredictions({_at(0): _curve(0, [110.0]), _at(1): _curve(1, [190.0])})

    score = LOAD_CURVE.scored_on.score(predictions, {_at(0)}, _actual([100.0] * 3))

    assert score.core_metric == pytest.approx(10.0)


def test_the_naive_forecast_is_scored_on_the_pairs_of_the_common_origins() -> None:
    """Load 100 a week before the target and 200 at it: the naive baseline is 50 % off.

    The other origin's target repeats its week-earlier load, which would halve the MAPE.
    """
    predictions = OriginPredictions({_at(168): _curve(168, [0.0]), _at(169): _curve(169, [0.0])})
    actual = _actual([100.0] * 169 + [200.0, 100.0])

    score = LOAD_CURVE.scored_on.naive_score(predictions, {_at(168)}, actual)

    assert score.core_metric == pytest.approx(50.0)


@pytest.mark.parametrize("contract", FORECAST_CONTRACTS)
def test_without_a_common_origin_no_forecast_can_be_scored(contract: OutputContract) -> None:
    predictions = OriginPredictions({_at(0): _curve(0, [100.0])})
    actual = _actual([100.0] * 3)

    assert contract.scored_on.score(predictions, set(), actual).core_metric is None
    assert contract.scored_on.naive_score(predictions, set(), actual).core_metric is None


def _window(origin: int, is_anomaly: bool) -> pd.DataFrame:
    """The verdict on the one window an origin scores, which ends at its anchor."""
    return pd.DataFrame(
        {"datetime": [_at(origin)], "is_anomaly": [is_anomaly], ORIGIN_COL: _at(origin)}
    )


def _verdicts(origin: int, *, clean: bool, injected: bool) -> OriginPredictions:
    kinds = ("sudden_drop", "pattern_swap", "level_shift")
    return OriginPredictions(
        {_at(origin): _window(origin, clean)},
        {_at(origin): {kind: _window(origin, injected) for kind in kinds}},
    )


def test_anomaly_flags_predict_one_hour_whatever_load_is_known() -> None:
    assert ANOMALY_FLAG.scored_on.horizon_hours(300) == 1


def test_anomaly_flags_are_also_predicted_under_each_synthetic_anomaly() -> None:
    history = _actual([1000.0] * 18 + [2000.0] * 12)

    injected = {
        name: inject(history)["load_mw"].tolist()
        for name, inject in ANOMALY_FLAG.scored_on.injections.items()
    }

    assert list(injected) == ["sudden_drop", "pattern_swap", "level_shift"]
    assert injected["sudden_drop"] == pytest.approx([1000.0] * 18 + [2000.0] * 6 + [1600.0] * 6)
    assert injected["pattern_swap"] == [1000.0] * 6 + [2000.0] * 12 + [1000.0] * 12
    assert injected["level_shift"] == pytest.approx([1000.0] * 6 + [1100.0] * 12 + [2200.0] * 12)


def test_anomaly_pair_days_count_the_dates_of_the_predicted_origins_without_actual_load() -> None:
    """Hours 0 and 1 share a date; hour 24 was refused and hour 48 is not asked about."""
    predicted = {_at(origin): _window(origin, False) for origin in (0, 1, 48)}

    days = ANOMALY_FLAG.scored_on.pair_days(
        predicted, {_at(0): 168, _at(1): 168, _at(24): 168}, _actual([])
    )

    assert days.tolist() == [1]


def test_the_naive_anomaly_baseline_reaches_every_origin() -> None:
    last_leads = {_at(0): 168, _at(24): -1}
    scored_on = ANOMALY_FLAG.scored_on

    days = scored_on.pair_days(scored_on.naive_reach(last_leads), last_leads, _actual([]))

    assert days.tolist() == [2]


def test_anomaly_flags_are_scored_on_the_common_origins_only() -> None:
    """The common origin catches every anomaly without a false alarm; the other does the reverse."""
    good, bad = _verdicts(0, clean=False, injected=True), _verdicts(1, clean=True, injected=False)
    predictions = OriginPredictions(good.predicted | bad.predicted, good.injected | bad.injected)

    score = ANOMALY_FLAG.scored_on.score(predictions, {_at(0)}, _actual([]))

    assert score.qualified
    assert score.core_metric == 1.0


def test_the_naive_anomaly_baseline_flags_nothing_at_the_common_origins() -> None:
    predictions = _verdicts(0, clean=True, injected=True)

    score = ANOMALY_FLAG.scored_on.naive_score(predictions, {_at(0)}, _actual([]))

    assert score.qualified
    assert score.core_metric == 0.0


def test_without_a_common_origin_no_anomaly_flag_can_be_scored() -> None:
    predictions = _verdicts(0, clean=False, injected=True)
    scored_on = ANOMALY_FLAG.scored_on

    assert scored_on.score(predictions, set(), _actual([])).core_metric is None
    assert scored_on.naive_score(predictions, set(), _actual([])).core_metric is None
