"""Unit tests for deriving nationwide hourly actual load from regional snapshots."""

from datetime import datetime, timedelta

import pandas as pd
import pytest

from shiro_mlops.data.hourly_actual_load import (
    HourWindow,
    catch_up_window,
    complete_region_loads,
    derive_hourly_actual_load,
    recent_completed_hours,
    uncovered_gap,
)
from shiro_mlops.data.taipower_regional_supply_demand import (
    REGIONAL_SUPPLY_DEMAND_REGIONS,
    KnownRegionalSupplyDemandSnapshot,
)

ONE_DAY = timedelta(days=1)
HOUR_13 = datetime(2026, 9, 26, 13, 0)
AFTER_HOUR_13 = datetime(2026, 9, 26, 14, 5)


def _sample(
    source_time: datetime,
    region_loads_wan_kw: tuple[float, ...] = (1000.0, 900.0, 1100.0, 40.0),
    *,
    observed_at: datetime | None = None,
    known_at: datetime | None = None,
    regions: tuple[str, ...] = REGIONAL_SUPPLY_DEMAND_REGIONS,
) -> list[KnownRegionalSupplyDemandSnapshot]:
    """Build regional snapshots for one source time, totaling 30,400 MW by default.

    Each is captured, and known, at its source time unless told otherwise.
    """
    return [
        KnownRegionalSupplyDemandSnapshot(
            observed_at=observed_at or source_time,
            region=region,
            source_time=source_time,
            generation_wan_kw=None,
            load_wan_kw=load,
            raw_payload={},
            known_at=known_at or observed_at or source_time,
        )
        for region, load in zip(regions, region_loads_wan_kw, strict=True)
    ]


def _samples_every_ten_minutes(start: datetime, count: int) -> list:
    snapshots = []
    for index in range(count):
        snapshots.extend(_sample(start + timedelta(minutes=10 * index)))
    return snapshots


def _derive(snapshots, *, completed_before=AFTER_HOUR_13, min_samples=4) -> pd.DataFrame:
    return derive_hourly_actual_load(
        snapshots, completed_before=completed_before, min_samples=min_samples
    )


def test_hourly_value_is_mean_of_four_region_sums_converted_to_mw_at_hour_start() -> None:
    snapshots = [
        *_sample(HOUR_13, (1000.0, 900.0, 1100.0, 40.0)),  # 3040 萬瓩
        *_sample(HOUR_13 + timedelta(minutes=10), (1010.0, 900.0, 1100.0, 40.0)),  # 3050
        *_sample(HOUR_13 + timedelta(minutes=20), (1020.0, 900.0, 1100.0, 40.0)),  # 3060
        *_sample(HOUR_13 + timedelta(minutes=30), (1030.0, 900.0, 1100.0, 40.0)),  # 3070
    ]

    hourly = _derive(snapshots)

    assert hourly["datetime"].tolist() == [pd.Timestamp(HOUR_13)]
    assert hourly["load_mw"].tolist() == [pytest.approx(30550.0)]
    assert hourly["sample_count"].tolist() == [4]


def test_samples_missing_a_region_or_with_mismatched_source_time_are_excluded() -> None:
    complete = _samples_every_ten_minutes(HOUR_13, 4)
    missing_east = _sample(
        HOUR_13 + timedelta(minutes=40),
        (9999.0, 9999.0, 9999.0),
        regions=("北部", "中部", "南部"),
    )
    # 同一觀測 slot 內東部來源時間落後，兩個來源時間都不是四區齊全的樣本。
    mismatched_slot = HOUR_13 + timedelta(minutes=50)
    mismatched = [
        *_sample(
            mismatched_slot,
            (9999.0, 9999.0, 9999.0),
            regions=("北部", "中部", "南部"),
        ),
        *_sample(
            mismatched_slot - timedelta(minutes=5),
            (9999.0,),
            observed_at=mismatched_slot,
            regions=("東部",),
        ),
    ]

    hourly = _derive([*complete, *missing_east, *mismatched])

    assert hourly["sample_count"].tolist() == [4]
    assert hourly["load_mw"].tolist() == [pytest.approx(30400.0)]


def test_repeated_source_time_across_observation_slots_counts_once() -> None:
    distinct = _samples_every_ten_minutes(HOUR_13, 3)
    repeated_capture = _sample(
        HOUR_13 + timedelta(minutes=20),
        observed_at=HOUR_13 + timedelta(minutes=30),
    )

    hourly = _derive([*distinct, *repeated_capture])

    assert hourly.empty


def test_complete_region_loads_keep_only_four_region_samples_counted_once() -> None:
    complete = HOUR_13 + timedelta(minutes=10)
    partial = HOUR_13 + timedelta(minutes=20)
    snapshots = [
        *_sample(complete, (1.0, 2.0, 3.0, 4.0), observed_at=complete),
        *_sample(complete, (10.0, 20.0, 30.0, 40.0), observed_at=complete + timedelta(minutes=10)),
        *_sample(partial, (1.0, 2.0, 3.0), regions=REGIONAL_SUPPLY_DEMAND_REGIONS[:3]),
    ]

    assert complete_region_loads(snapshots) == {
        complete: {"北部": 10.0, "中部": 20.0, "南部": 30.0, "東部": 40.0}
    }


def test_hour_with_fewer_valid_samples_than_threshold_is_not_produced() -> None:
    snapshots = _samples_every_ten_minutes(HOUR_13, 3)

    assert _derive(snapshots, min_samples=4).empty
    assert _derive(snapshots, min_samples=3)["sample_count"].tolist() == [3]


def test_unfinished_hour_is_not_produced() -> None:
    snapshots = _samples_every_ten_minutes(HOUR_13, 6)

    hourly = _derive(snapshots, completed_before=HOUR_13 + timedelta(minutes=55))

    assert hourly.empty


def test_samples_are_bucketed_into_half_open_hours() -> None:
    snapshots = [
        *_samples_every_ten_minutes(HOUR_13 + timedelta(minutes=20), 4),  # 13:20..13:50
        *_sample(HOUR_13 + timedelta(hours=1), (5000.0, 5000.0, 5000.0, 5000.0)),  # 14:00
    ]

    hourly = _derive(snapshots, completed_before=HOUR_13 + timedelta(hours=2), min_samples=1)

    assert hourly["datetime"].tolist() == [
        pd.Timestamp(HOUR_13),
        pd.Timestamp(HOUR_13 + timedelta(hours=1)),
    ]
    assert hourly["sample_count"].tolist() == [4, 1]
    assert hourly["load_mw"].tolist() == [pytest.approx(30400.0), pytest.approx(200000.0)]


def test_an_hour_whose_samples_were_all_known_before_it_ended_is_known_at_its_end() -> None:
    hourly = _derive(_samples_every_ten_minutes(HOUR_13, 6))

    assert hourly["known_at"].tolist() == [pd.Timestamp("2026-09-26 14:00")]


def test_an_hour_is_known_once_its_latest_sample_is() -> None:
    late = HOUR_13 + timedelta(hours=3, minutes=7)
    snapshots = [
        *_samples_every_ten_minutes(HOUR_13, 4),
        *_sample(HOUR_13 + timedelta(minutes=40), known_at=late),
        *_sample(HOUR_13 + timedelta(minutes=50)),
    ]

    assert _derive(snapshots)["known_at"].tolist() == [pd.Timestamp("2026-09-26 16:07")]


def test_a_sample_captured_in_several_slots_is_known_from_the_first_but_takes_the_last_value() -> (
    None
):
    """The slot captured last is also stored first here: slot order picks the value, not ``known_at``."""
    repeated = HOUR_13 + timedelta(minutes=50)
    first_known = HOUR_13 + timedelta(hours=1, minutes=5)
    snapshots = [
        *_samples_every_ten_minutes(HOUR_13, 3),
        *_sample(repeated, observed_at=HOUR_13 + timedelta(hours=1, minutes=20)),
        *_sample(
            repeated,
            (1100.0, 1000.0, 1200.0, 140.0),  # 3440 萬瓩
            observed_at=HOUR_13 + timedelta(hours=1, minutes=40),
            known_at=first_known,
        ),
    ]

    hourly = _derive(snapshots)

    assert hourly["known_at"].tolist() == [pd.Timestamp(first_known)]
    assert hourly["load_mw"].tolist() == [pytest.approx((3 * 30400.0 + 34400.0) / 4)]


def test_a_sample_whose_regions_arrive_in_different_slots_is_known_once_all_four_are() -> None:
    """東部 completes the sample at 14:20; the 14:30 slot repeats 北部 and adds nothing."""
    scattered = HOUR_13 + timedelta(minutes=50)
    snapshots = [
        *_samples_every_ten_minutes(HOUR_13, 3),
        *_sample(
            scattered,
            (1000.0, 900.0, 1100.0),
            observed_at=HOUR_13 + timedelta(hours=1),
            regions=REGIONAL_SUPPLY_DEMAND_REGIONS[:3],
        ),
        *_sample(
            scattered,
            (40.0,),
            observed_at=HOUR_13 + timedelta(hours=1, minutes=20),
            regions=("東部",),
        ),
        *_sample(
            scattered,
            (1000.0,),
            observed_at=HOUR_13 + timedelta(hours=1, minutes=30),
            regions=("北部",),
        ),
    ]

    assert _derive(snapshots)["known_at"].tolist() == [pd.Timestamp("2026-09-26 14:20")]


def test_the_order_snapshots_are_read_in_changes_nothing() -> None:
    snapshots = [
        *_sample(HOUR_13, (1091.7, 977.5, 1146.3, 38.5)),
        *_sample(HOUR_13, (1092.4, 978.1, 1145.9, 38.6), observed_at=HOUR_13 + ONE_DAY),
        *_sample(HOUR_13 + timedelta(minutes=10), (1088.2, 975.6, 1140.7, 38.4)),
    ]

    derived = _derive(snapshots, min_samples=1)
    reordered = _derive(snapshots[::-1], min_samples=1)

    pd.testing.assert_frame_equal(derived, reordered, check_exact=True)


def test_min_samples_must_be_positive() -> None:
    with pytest.raises(ValueError, match="min_samples"):
        _derive([], min_samples=0)


def test_recent_completed_hours_ends_at_current_hour_start() -> None:
    window = recent_completed_hours(datetime(2026, 9, 26, 14, 5, 30), hours=3)

    assert window.start == datetime(2026, 9, 26, 11, 0)
    assert window.end == datetime(2026, 9, 26, 14, 0)


TICK_14_05 = datetime(2026, 9, 26, 14, 5)


def _catch_up(latest_derived_hour: datetime | None) -> HourWindow:
    return catch_up_window(TICK_14_05, latest_derived_hour, recent_hours=3, max_catchup_hours=24)


def test_catch_up_window_keeps_recent_hours_when_derivation_is_current() -> None:
    window = _catch_up(datetime(2026, 9, 26, 13, 0))

    assert window == HourWindow(datetime(2026, 9, 26, 11, 0), datetime(2026, 9, 26, 14, 0))


def test_catch_up_window_starts_after_latest_derived_hour_after_an_outage() -> None:
    """The boundary hour right after the last derived one is recomputed once ingestion resumes."""
    window = _catch_up(datetime(2026, 9, 26, 2, 0))

    assert window == HourWindow(datetime(2026, 9, 26, 3, 0), datetime(2026, 9, 26, 14, 0))


def test_catch_up_window_is_capped_when_outage_exceeds_the_limit() -> None:
    window = _catch_up(datetime(2026, 9, 20, 2, 0))

    assert window == HourWindow(datetime(2026, 9, 25, 14, 0), datetime(2026, 9, 26, 14, 0))


def test_catch_up_window_without_derived_hours_scans_up_to_the_limit() -> None:
    window = _catch_up(None)

    assert window == HourWindow(datetime(2026, 9, 25, 14, 0), datetime(2026, 9, 26, 14, 0))


def test_catch_up_limit_must_cover_the_recent_recompute_hours() -> None:
    with pytest.raises(ValueError, match="max_catchup_hours"):
        catch_up_window(TICK_14_05, None, recent_hours=3, max_catchup_hours=2)


def test_uncovered_gap_reports_hours_skipped_by_the_cap() -> None:
    window = _catch_up(datetime(2026, 9, 20, 2, 0))

    assert uncovered_gap(datetime(2026, 9, 20, 2, 0), window) == HourWindow(
        datetime(2026, 9, 20, 3, 0), datetime(2026, 9, 25, 14, 0)
    )


@pytest.mark.parametrize(
    "latest_derived_hour",
    [None, datetime(2026, 9, 26, 2, 0), datetime(2026, 9, 26, 13, 0)],
)
def test_uncovered_gap_is_none_when_the_window_reaches_the_latest_derived_hour(
    latest_derived_hour: datetime | None,
) -> None:
    assert uncovered_gap(latest_derived_hour, _catch_up(latest_derived_hour)) is None
