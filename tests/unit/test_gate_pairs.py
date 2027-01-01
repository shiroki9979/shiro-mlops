"""Whether a gate window holds enough pairs to judge (ADR-0020 §2.3, ml-tasks reference §8.1).

``pair_sufficiency`` answers on frames in memory; the evaluation that feeds it is tested
through the runner in tests/integration/test_evaluation_gate.py.
"""

from collections.abc import Iterable, Mapping

import pandas as pd
import pytest

from shiro_mlops.contracts.output_contracts import (
    ANOMALY_FLAG,
    LOAD_CURVE,
    ORIGIN_COL,
    AnomalyFlag,
    LoadCurve,
)
from shiro_mlops.ml_tasks.gate import PairSufficiency, pair_sufficiency

WHOLE_WINDOW = range(1, 9)
"""November days with one origin each: one more than the 7 every lead hour needs."""
ALL_LOAD_KNOWN = "2026-11-30 23:00"


def _hour(day: int, hour: int = 10) -> pd.Timestamp:
    return pd.Timestamp(2026, 11, day, hour)


def _last_leads(days: Iterable[int], last_lead: int = 168) -> dict[pd.Timestamp, int]:
    return {_hour(day): last_lead for day in days}


def _predicted(days: Iterable[int], leads: int = 168) -> dict[pd.Timestamp, pd.DataFrame]:
    """What a model admitted at one origin a day predicted: ``leads`` hours from each."""
    return {
        _hour(day): pd.DataFrame(
            {
                "datetime": pd.date_range(_hour(day, 11), periods=leads, freq="h"),
                ORIGIN_COL: _hour(day),
            }
        )
        for day in days
    }


def _actual(through: str = ALL_LOAD_KNOWN) -> pd.DataFrame:
    hours = pd.date_range("2026-11-01", through, freq="h")
    return pd.DataFrame({"datetime": hours, "load_mw": 30000.0})


def _on_load_curve(
    last_leads: Mapping[pd.Timestamp, int],
    candidate: Mapping[pd.Timestamp, pd.DataFrame],
    opponent: Mapping[pd.Timestamp, pd.DataFrame] | None,
    actual: pd.DataFrame | None = None,
) -> PairSufficiency:
    return pair_sufficiency(
        LOAD_CURVE, last_leads, candidate, opponent, _actual() if actual is None else actual
    )


def test_seven_days_of_pairs_at_every_lead_hour_are_enough_against_the_naive_baseline() -> None:
    days = range(1, 8)

    found = _on_load_curve(_last_leads(days), _predicted(days), None)

    assert found == PairSufficiency(enough_window=True, enough_pairs=True)


@pytest.mark.parametrize(
    ("days", "actual_through"),
    [
        pytest.param(range(1, 7), ALL_LOAD_KNOWN, id="six days of origins"),
        # 第 7 日 10 時的起點，提前 168 小時是第 14 日 10 時。
        pytest.param(range(1, 8), "2026-11-14 09:00", id="lead 168 has actual load on six days"),
    ],
)
def test_six_days_of_pairs_at_some_lead_hour_are_too_few(days: range, actual_through: str) -> None:
    found = _on_load_curve(_last_leads(days), _predicted(days), None, _actual(actual_through))

    assert found == PairSufficiency(enough_window=False, enough_pairs=False)


def test_several_origins_on_one_day_count_as_one_day() -> None:
    hours = pd.date_range("2026-11-01 00:00", "2026-11-06 23:00", freq="h")

    found = _on_load_curve(dict.fromkeys(hours, 168), {}, None)

    assert not found.enough_window


def test_lead_hours_serving_reaches_from_no_origin_are_not_required() -> None:
    days = range(1, 8)

    found = _on_load_curve(_last_leads(days, 167), _predicted(days, leads=167), None)

    assert found == PairSufficiency(enough_window=True, enough_pairs=True)


def test_a_lead_hour_reached_from_one_origin_is_required_on_seven_days() -> None:
    last_leads = _last_leads(range(1, 8), 167) | _last_leads([8], 168)

    assert not _on_load_curve(last_leads, {}, None).enough_window


def test_an_origin_serving_reaches_no_lead_hour_from_adds_no_pairs() -> None:
    """An allowed lag above 168 hours admits an anchor so old that its last lead hour is negative."""
    days = range(1, 8)

    found = _on_load_curve(_last_leads(days) | _last_leads([8], -1), _predicted(days), None)

    assert found == PairSufficiency(enough_window=True, enough_pairs=True)


def test_the_naive_baseline_judges_the_window_on_every_origin_serving_can_predict_at() -> None:
    """The candidate is refused at two of eight days: the window is enough, its pairs are not."""
    found = _on_load_curve(_last_leads(WHOLE_WINDOW), _predicted(range(1, 7)), None)

    assert found == PairSufficiency(enough_window=True, enough_pairs=False)


def test_an_opponent_model_judges_the_window_on_the_origins_it_was_admitted_at() -> None:
    """Six days for the opponent are too few, whatever the candidate was admitted at."""
    found = _on_load_curve(
        _last_leads(WHOLE_WINDOW), _predicted(WHOLE_WINDOW), _predicted(range(1, 7))
    )

    assert found == PairSufficiency(enough_window=False, enough_pairs=False)


def test_common_origins_on_too_few_days_are_not_enough_in_a_window_that_is() -> None:
    """Each side is admitted at seven days, six of them common."""
    found = _on_load_curve(
        _last_leads(WHOLE_WINDOW), _predicted(range(1, 8)), _predicted(range(2, 9))
    )

    assert found == PairSufficiency(enough_window=True, enough_pairs=False)


def test_seven_common_days_are_enough_against_an_opponent_model() -> None:
    found = _on_load_curve(
        _last_leads(WHOLE_WINDOW), _predicted(range(1, 8)), _predicted(WHOLE_WINDOW)
    )

    assert found == PairSufficiency(enough_window=True, enough_pairs=True)


@pytest.mark.parametrize(
    ("short_side", "enough_window"), [("candidate", True), ("opponent", False)]
)
def test_a_served_lead_hour_either_side_did_not_predict_has_no_pairs(
    short_side: str, enough_window: bool
) -> None:
    """The opponent's own predictions judge the window; both sides' judge the common origins."""
    full, short = _predicted(WHOLE_WINDOW), _predicted(WHOLE_WINDOW, leads=24)
    candidate, opponent = (short, full) if short_side == "candidate" else (full, short)

    found = _on_load_curve(_last_leads(WHOLE_WINDOW), candidate, opponent)

    assert found == PairSufficiency(enough_window=enough_window, enough_pairs=False)


@pytest.mark.parametrize("contract", [LOAD_CURVE, ANOMALY_FLAG], ids=["load_curve", "anomaly_flag"])
@pytest.mark.parametrize("opponent", [None, {}], ids=["naive baseline", "opponent model"])
def test_without_any_origin_serving_can_predict_at_nothing_is_enough(
    contract: LoadCurve | AnomalyFlag, opponent: dict[pd.Timestamp, pd.DataFrame] | None
) -> None:
    found = pair_sufficiency(contract, {}, {}, opponent, _actual())

    assert found == PairSufficiency(enough_window=False, enough_pairs=False)


@pytest.mark.parametrize(
    ("candidate_days", "opponent_days", "expected"),
    [
        pytest.param(range(1, 8), None, PairSufficiency(True, True), id="naive, both enough"),
        pytest.param(range(1, 7), None, PairSufficiency(True, False), id="naive, six days"),
        pytest.param(range(1, 8), range(1, 9), PairSufficiency(True, True), id="both enough"),
        pytest.param(range(1, 9), range(1, 7), PairSufficiency(False, False), id="short opponent"),
        pytest.param(range(1, 8), range(2, 9), PairSufficiency(True, False), id="six common days"),
    ],
)
def test_the_anomaly_flag_needs_origins_on_seven_days_and_no_pairs_at_lead_hours(
    candidate_days: range, opponent_days: range | None, expected: PairSufficiency
) -> None:
    """Each origin scores the one window ending at its anchor, so no actual load is needed."""
    found = pair_sufficiency(
        ANOMALY_FLAG,
        _last_leads(WHOLE_WINDOW),
        _predicted(candidate_days, leads=1),
        None if opponent_days is None else _predicted(opponent_days, leads=1),
        _actual().head(0),
    )

    assert found == expected
