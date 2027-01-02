"""Output contracts (ADR-0019 §2.4): each one scores, baselines and judges health its own way.

Expected values are worked by hand from the contract definitions in
docs/reference/ml-tasks.md §5, never recomputed the way the scorer does.
"""

import pandas as pd
import pytest

from shiro_mlops.contracts.output_contracts import (
    ANOMALY_FLAG,
    HIGH_LOAD_ALERT,
    LOAD_CURVE,
    OUTPUT_CONTRACTS,
    HealthStatus,
    UnknownOutputContractError,
    get_output_contract,
)

T0 = pd.Timestamp("2026-09-01 00:00")


def _hours(count: int, start: pd.Timestamp = T0) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=count, freq="h")


def _actual(values: list[float], start: pd.Timestamp = T0) -> pd.DataFrame:
    return pd.DataFrame({"datetime": _hours(len(values), start), "load_mw": values})


def _at(hour: int) -> pd.Timestamp:
    return T0 + pd.Timedelta(hours=hour)


def test_three_named_contracts_are_registered() -> None:
    assert set(OUTPUT_CONTRACTS) == {"load_curve", "high_load_alert", "anomaly_flag"}
    assert get_output_contract("load_curve") is LOAD_CURVE


def test_an_unknown_contract_name_is_refused_with_the_registered_names() -> None:
    with pytest.raises(UnknownOutputContractError, match="anomaly_flag"):
        get_output_contract("load_shape")


@pytest.mark.parametrize(
    ("contract", "fields"),
    [
        (LOAD_CURVE, {"datetime", "predicted_load_mw"}),
        (HIGH_LOAD_ALERT, {"datetime", "is_high_load", "probability", "threshold_mw"}),
        (ANOMALY_FLAG, {"datetime", "anomaly_score", "is_anomaly", "threshold"}),
    ],
)
def test_each_contract_names_its_fields_and_commits_to_168_hours(contract, fields) -> None:
    assert set(contract.item.model_fields) == fields
    assert contract.max_horizon_hours == 168
    assert contract.item.__doc__


def test_load_curve_averages_one_mape_per_lead_with_equal_weight() -> None:
    """Lead 1 has two pairs (10 % and 5 %), lead 2 one pair (30 %): (7.5 + 30) / 2, not 15."""
    actual = _actual([100.0, 100.0, 200.0], start=_at(0))
    predictions = pd.DataFrame(
        {
            "origin": [_at(0), _at(1), _at(0)],
            "datetime": [_at(1), _at(2), _at(2)],
            "predicted_load_mw": [110.0, 190.0, 140.0],
        }
    )

    score = LOAD_CURVE.score(predictions, actual)

    assert score.core_metric == pytest.approx(18.75)
    assert score.qualified
    assert score.metrics["mape_lead_1"] == pytest.approx(7.5)
    assert score.metrics["mape_lead_2"] == pytest.approx(30.0)


def test_load_curve_ignores_pairs_without_actual_load_or_beyond_the_committed_range() -> None:
    actual = _actual([100.0, 100.0])
    predictions = pd.DataFrame(
        {
            "origin": [_at(0), _at(0), _at(-168)],
            "datetime": [_at(1), _at(5), _at(1)],
            "predicted_load_mw": [90.0, 1.0, 1.0],
        }
    )

    score = LOAD_CURVE.score(predictions, actual)

    assert score.core_metric == pytest.approx(10.0)
    assert set(score.metrics) == {"mape_lead_1"}


def test_load_curve_without_any_scorable_pair_cannot_be_computed() -> None:
    predictions = pd.DataFrame(
        {"origin": [_at(0)], "datetime": [_at(1)], "predicted_load_mw": [100.0]}
    )

    assert LOAD_CURVE.score(predictions, _actual([], start=_at(0))).core_metric is None


def test_load_curve_naive_baseline_repeats_the_load_168_hours_before_the_target() -> None:
    actual = _actual([1000.0 + 10 * hour for hour in range(170)])
    pairs = pd.DataFrame({"origin": [_at(168), _at(168)], "datetime": [_at(169), _at(170)]})

    naive = LOAD_CURVE.naive_baseline(pairs, actual)

    assert naive["predicted_load_mw"].tolist() == [1010.0, 1020.0]
    assert naive["datetime"].tolist() == [_at(169), _at(170)]


def test_load_curve_health_and_comparison_direction() -> None:
    assert LOAD_CURVE.core_metric == "mape"
    assert LOAD_CURVE.higher_is_better is False


# 28 日門檻窗：錨點（第 671 小時）前 672 小時的負載為 1..672，P90（線性內插）= 1 + 0.9 × 671。
WINDOW_HOURS = 28 * 24
ORIGIN = _at(WINDOW_HOURS - 1)
P90_OF_ONE_TO_672 = 604.9


def _alert_actual(targets: list[float]) -> pd.DataFrame:
    return _actual([float(value) for value in range(1, WINDOW_HOURS + 1)] + targets)


def _lead(hours: int) -> pd.Timestamp:
    return ORIGIN + pd.Timedelta(hours=hours)


def test_high_load_label_is_the_p90_of_the_28_days_ending_at_the_anchor() -> None:
    assert HIGH_LOAD_ALERT.label.window_days == 28
    assert HIGH_LOAD_ALERT.label.quantile == 0.9
    load = _alert_actual([]).set_index("datetime")["load_mw"]

    thresholds = HIGH_LOAD_ALERT.label.thresholds(load)

    assert thresholds.loc[ORIGIN] == pytest.approx(P90_OF_ONE_TO_672)
    assert pd.isna(thresholds.loc[ORIGIN - pd.Timedelta(hours=1)])


def test_high_load_alert_scores_the_f1_of_verdicts_against_the_contract_labels() -> None:
    """Targets 700, 500, 650, 600 against 604.9 are high, low, high, low.

    Verdicts True, True, True, False give two hits, one false alarm and no miss:
    precision 2/3, recall 1, F1 0.8. Probabilities play no part.
    """
    actual = _alert_actual([700.0, 500.0, 650.0, 600.0])
    predictions = pd.DataFrame(
        {
            "origin": [ORIGIN] * 4,
            "datetime": [_lead(1), _lead(2), _lead(3), _lead(4)],
            "is_high_load": [True, True, True, False],
            "probability": [0.1, 0.9, 0.2, 0.99],
            "threshold_mw": [1.0] * 4,
        }
    )

    score = HIGH_LOAD_ALERT.score(predictions, actual)

    assert score.core_metric == pytest.approx(0.8)
    assert score.metrics["precision"] == pytest.approx(2 / 3)
    assert score.metrics["recall"] == pytest.approx(1.0)


def test_high_load_alert_without_any_high_load_hour_cannot_be_computed() -> None:
    actual = _alert_actual([500.0, 600.0])
    predictions = pd.DataFrame(
        {
            "origin": [ORIGIN] * 2,
            "datetime": [_lead(1), _lead(2)],
            "is_high_load": [False, True],
            "probability": [0.0, 1.0],
            "threshold_mw": [1.0] * 2,
        }
    )

    assert HIGH_LOAD_ALERT.score(predictions, actual).core_metric is None


def test_high_load_alert_ignores_pairs_outside_the_committed_lead_hours() -> None:
    """Leads 1 and 168 are high load and flagged: F1 1. The load at leads 0 and -1 (672, 671)
    and at lead 169 is high too but not flagged; scored, those misses would cut the F1 to 4/7."""
    actual = _alert_actual([700.0] * 169)
    predictions = pd.DataFrame(
        {
            "origin": [ORIGIN] * 5,
            "datetime": [_lead(-1), _lead(0), _lead(1), _lead(168), _lead(169)],
            "is_high_load": [False, False, True, True, False],
            "probability": [0.0, 0.0, 1.0, 1.0, 0.0],
            "threshold_mw": [P90_OF_ONE_TO_672] * 5,
        }
    )

    score = HIGH_LOAD_ALERT.score(predictions, actual)

    assert score.core_metric == pytest.approx(1.0)
    assert score.metrics["pairs"] == 2


def test_high_load_alert_with_high_load_only_outside_the_lead_hours_cannot_be_computed() -> None:
    """The load at lead 0 (672) is high and flagged, but the only committed lead hour is low."""
    actual = _alert_actual([500.0])
    predictions = pd.DataFrame(
        {
            "origin": [ORIGIN] * 2,
            "datetime": [_lead(0), _lead(1)],
            "is_high_load": [True, False],
            "probability": [1.0, 0.0],
            "threshold_mw": [P90_OF_ONE_TO_672] * 2,
        }
    )

    assert HIGH_LOAD_ALERT.score(predictions, actual).core_metric is None


def test_high_load_alert_naive_baseline_asks_whether_the_hour_a_week_earlier_was_high() -> None:
    """Lead 1 looks back to hour 504 (load 505, low); lead 101 to hour 604 (load 605, high)."""
    actual = _alert_actual([])
    pairs = pd.DataFrame({"origin": [ORIGIN, ORIGIN], "datetime": [_lead(1), _lead(101)]})

    naive = HIGH_LOAD_ALERT.naive_baseline(pairs, actual)

    assert naive["is_high_load"].tolist() == [False, True]
    assert naive["threshold_mw"].tolist() == pytest.approx([P90_OF_ONE_TO_672] * 2)
    assert HIGH_LOAD_ALERT.higher_is_better is True


def _flags(flagged: int, total: int) -> pd.DataFrame:
    return pd.DataFrame(
        {"datetime": _hours(total), "is_anomaly": [True] * flagged + [False] * (total - flagged)}
    )


def test_anomaly_flag_averages_recall_over_the_three_synthetic_anomalies() -> None:
    """One false alarm in 20 clean windows is the 5 % cap; recalls 3/4, 1/4, 2/4 average 0.5."""
    score = ANOMALY_FLAG.score(
        _flags(1, 20),
        {"sudden_drop": _flags(3, 4), "pattern_swap": _flags(1, 4), "level_shift": _flags(2, 4)},
    )

    assert score.qualified
    assert score.core_metric == pytest.approx(0.5)
    assert score.metrics["false_positive_rate"] == pytest.approx(0.05)
    assert score.metrics["recall_sudden_drop"] == pytest.approx(0.75)


def test_anomaly_flag_above_the_false_positive_cap_is_not_qualified() -> None:
    score = ANOMALY_FLAG.score(
        _flags(2, 20),
        {"sudden_drop": _flags(4, 4), "pattern_swap": _flags(4, 4), "level_shift": _flags(4, 4)},
    )

    assert not score.qualified
    assert score.metrics["false_positive_rate"] == pytest.approx(0.1)


def test_anomaly_flag_without_clean_windows_cannot_be_computed() -> None:
    score = ANOMALY_FLAG.score(
        _flags(0, 0),
        {"sudden_drop": _flags(1, 4), "pattern_swap": _flags(1, 4), "level_shift": _flags(1, 4)},
    )

    assert score.core_metric is None


def test_anomaly_flag_refuses_a_missing_synthetic_anomaly() -> None:
    with pytest.raises(ValueError, match="level_shift"):
        ANOMALY_FLAG.score(
            _flags(0, 4), {"sudden_drop": _flags(1, 4), "pattern_swap": _flags(1, 4)}
        )


def test_anomaly_flag_naive_baseline_never_flags_and_scores_zero_recall() -> None:
    hours = pd.DataFrame({"datetime": _hours(4)})

    naive = ANOMALY_FLAG.naive_baseline(hours)
    score = ANOMALY_FLAG.score(
        naive, {kind: naive for kind in ("sudden_drop", "pattern_swap", "level_shift")}
    )

    assert not naive["is_anomaly"].any()
    assert score.qualified
    assert score.core_metric == 0.0


def _history(hours: int) -> pd.DataFrame:
    """Load 1000, 1001, ... MW: each hour's load names its position."""
    return pd.DataFrame(
        {"datetime": _hours(hours), "load_mw": [1000.0 + hour for hour in range(hours)]}
    )


def _injected(kind: str) -> list[float]:
    return ANOMALY_FLAG.inject(_history(30), kind)["load_mw"].tolist()


def test_a_sudden_drop_cuts_the_last_six_hours_by_a_fifth() -> None:
    injected = _injected("sudden_drop")

    assert injected[:24] == [1000.0 + hour for hour in range(24)]
    assert injected[24:] == pytest.approx([0.8 * (1000.0 + hour) for hour in range(24, 30)])


def test_a_pattern_swap_rotates_the_last_day_by_twelve_hours() -> None:
    injected = _injected("pattern_swap")

    assert injected[:6] == [1000.0 + hour for hour in range(6)]
    assert injected[6:18] == [1000.0 + hour for hour in range(18, 30)]
    assert injected[18:] == [1000.0 + hour for hour in range(6, 18)]


def test_a_level_shift_raises_the_last_day_by_a_tenth() -> None:
    injected = _injected("level_shift")

    assert injected[:6] == [1000.0 + hour for hour in range(6)]
    assert injected[6:] == pytest.approx([1.1 * (1000.0 + hour) for hour in range(6, 30)])


def test_injection_refuses_an_unknown_anomaly() -> None:
    with pytest.raises(ValueError, match="unknown synthetic anomaly"):
        ANOMALY_FLAG.inject(_history(30), "blackout")


def _health(contract, thresholds: dict[str, float], metrics: dict[str, float]):
    return contract.assess_health(contract.health_model.model_validate(thresholds), metrics)


@pytest.mark.parametrize(
    ("mape", "expected"),
    [(9.99, HealthStatus.HEALTHY), (10.0, HealthStatus.WARNING), (25.0, HealthStatus.WARNING)],
)
def test_load_curve_health_compares_mape_with_the_configured_ceiling(
    mape: float, expected: HealthStatus
) -> None:
    assessment = _health(LOAD_CURVE, {"max_mape": 10.0}, {"mape": mape, "rmse": 1.0})

    assert assessment.status is expected
    assert "max_mape" in assessment.reason


def test_load_curve_health_without_a_mape_metric_warns_instead_of_passing() -> None:
    assessment = _health(LOAD_CURVE, {"max_mape": 10.0}, {"rmse": 1.0})

    assert assessment.status is HealthStatus.WARNING
    assert "mape" in assessment.reason


ALERT_HEALTH = {"min_precision": 0.6, "min_recall": 0.5, "min_f1": 0.55}


@pytest.mark.parametrize(
    ("metrics", "expected", "named"),
    [
        ({"precision": 0.6, "recall": 0.5, "f1": 0.55}, HealthStatus.HEALTHY, "min_f1"),
        ({"precision": 0.59, "recall": 0.9, "f1": 0.7}, HealthStatus.WARNING, "min_precision"),
        ({"precision": 0.9, "recall": 0.49, "f1": 0.6}, HealthStatus.WARNING, "min_recall"),
        ({"precision": 0.9, "recall": 0.9, "f1": 0.5}, HealthStatus.WARNING, "min_f1"),
    ],
)
def test_high_load_alert_health_requires_each_metric_to_reach_its_floor(
    metrics: dict[str, float], expected: HealthStatus, named: str
) -> None:
    assessment = _health(HIGH_LOAD_ALERT, ALERT_HEALTH, metrics)

    assert assessment.status is expected
    assert named in assessment.reason


@pytest.mark.parametrize("missing", ["precision", "recall", "f1"])
def test_high_load_alert_health_without_a_metric_warns_instead_of_passing(missing: str) -> None:
    metrics = {name: 0.9 for name in ("precision", "recall", "f1") if name != missing}

    assessment = _health(HIGH_LOAD_ALERT, ALERT_HEALTH, metrics)

    assert assessment.status is HealthStatus.WARNING
    assert missing in assessment.reason


ANOMALY_HEALTH = {"min_recall": 0.8, "max_false_positive_rate": 0.05}


@pytest.mark.parametrize(
    ("recall", "false_positive_rate", "expected"),
    [
        (0.8, 0.05, HealthStatus.HEALTHY),
        (0.79, 0.01, HealthStatus.WARNING),
        (0.95, 0.06, HealthStatus.WARNING),
    ],
)
def test_anomaly_flag_health_requires_minimum_recall_and_maximum_false_positive_rate(
    recall: float, false_positive_rate: float, expected: HealthStatus
) -> None:
    assessment = _health(
        ANOMALY_FLAG,
        ANOMALY_HEALTH,
        {"recall": recall, "false_positive_rate": false_positive_rate},
    )

    assert assessment.status is expected
    assert "min_recall" in assessment.reason
    assert "max_false_positive_rate" in assessment.reason


@pytest.mark.parametrize("missing", ["recall", "false_positive_rate"])
def test_anomaly_flag_health_without_a_required_metric_warns_instead_of_passing(
    missing: str,
) -> None:
    metrics = {"recall": 0.9, "false_positive_rate": 0.01}
    del metrics[missing]

    assessment = _health(ANOMALY_FLAG, ANOMALY_HEALTH, metrics)

    assert assessment.status is HealthStatus.WARNING
    assert missing in assessment.reason
