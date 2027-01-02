"""Pairing issued forecast steps with valid hourly observations for the forecast track record (ADR-0013 §2.2)."""

from datetime import datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import text

from shiro_mlops.data.forecast_track_record import TrackRecordWindow
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from tests.helpers import insert_other_source_load_row, write_derived_load

WINDOW_START = datetime(2026, 11, 18, 0, 0)
WINDOW_END = datetime(2026, 11, 21, 0, 0)
WINDOW = TrackRecordWindow(start=WINDOW_START, end=WINDOW_END)


def _issue(
    repo: TimeSeriesRepository,
    issued_at: datetime,
    target_hours: list[datetime],
    *,
    status: str = "normal",
) -> None:
    """Issue a forecast whose step for each target hour predicts 30000 MW plus its index."""
    repo.issued_forecast_store.insert(
        DYNAMIC_HORIZON_FORECAST,
        IssuedForecast(
            issued_at=issued_at,
            load_anchor=issued_at.replace(minute=0) - timedelta(hours=1),
            status=status,
            model_sha256="a" * 64,
            mlflow_model_version=None,
            steps=tuple(
                IssuedForecastStep(target_hour=hour, predicted_load_mw=30000.0 + index)
                for index, hour in enumerate(target_hours)
            ),
        ),
    )


def _observe(
    repo: TimeSeriesRepository, hours: list[datetime], *, subject: str = "nationwide"
) -> None:
    """Persist derived hourly load of 25000 MW for each hour."""
    write_derived_load(
        repo.engine,
        pd.DataFrame({"datetime": hours, "load_mw": [25000.0] * len(hours)}),
        subject=subject,
    )


def _pairs(repo: TimeSeriesRepository) -> list[tuple[datetime, datetime, int]]:
    return [
        (pair.issued_at, pair.target_hour, pair.lead_time_hours)
        for pair in repo.forecast_track_record_store.fetch_pairs(
            DYNAMIC_HORIZON_FORECAST, WINDOW, subject="nationwide"
        )
    ]


def test_load_origin_behind_the_issue_time_pairs_only_hours_after_it(
    test_repo: TimeSeriesRepository,
) -> None:
    """Load origin 08:00, issued 10:15: 09:00 and 10:00 are stored steps but not forecasts."""
    issued_at = datetime(2026, 11, 19, 10, 15)
    targets = [
        datetime(2026, 11, 19, 9, 0),
        datetime(2026, 11, 19, 10, 0),
        datetime(2026, 11, 19, 11, 0),
    ]
    test_repo.issued_forecast_store.insert(
        DYNAMIC_HORIZON_FORECAST,
        IssuedForecast(
            issued_at=issued_at,
            load_anchor=datetime(2026, 11, 19, 8, 0),
            status="normal",
            model_sha256="a" * 64,
            mlflow_model_version=None,
            steps=tuple(
                IssuedForecastStep(target_hour=hour, predicted_load_mw=30000.0) for hour in targets
            ),
        ),
    )
    _observe(test_repo, targets)

    assert _pairs(test_repo) == [(issued_at, datetime(2026, 11, 19, 11, 0), 1)]


def test_lead_time_rounds_up_from_the_issue_time_and_skips_hours_not_after_it(
    test_repo: TimeSeriesRepository,
) -> None:
    """Issued at 10:15: 10:00 is not a forecast, 11:00 is lead 1, the next day's 10:00 is lead 24."""
    issued_at = datetime(2026, 11, 19, 10, 15)
    targets = [
        datetime(2026, 11, 19, 9, 0),
        datetime(2026, 11, 19, 10, 0),
        datetime(2026, 11, 19, 11, 0),
        datetime(2026, 11, 20, 10, 0),
    ]
    _issue(test_repo, issued_at, targets)
    _observe(test_repo, targets)

    assert _pairs(test_repo) == [
        (issued_at, datetime(2026, 11, 19, 11, 0), 1),
        (issued_at, datetime(2026, 11, 20, 10, 0), 24),
    ]


def test_issued_steps_join_hourly_load_on_the_target_hour_in_sql(
    test_repo: TimeSeriesRepository,
) -> None:
    """Both tables store one UTC form, so a plain SQL equality join pairs them."""
    target = datetime(2026, 11, 19, 11, 0)
    _issue(test_repo, datetime(2026, 11, 19, 10, 15), [target])
    _observe(test_repo, [target])

    with test_repo.engine.connect() as conn:
        joined = conn.execute(
            text(
                "SELECT step.predicted_load_mw, actual.load_mw "
                "FROM issued_forecast_step AS step "
                "JOIN raw_taipower_load AS actual ON actual.time = step.target_hour"
            )
        ).all()

    assert [tuple(row) for row in joined] == [(30000.0, 25000.0)]


@pytest.mark.parametrize(
    "observe_other",
    [
        pytest.param(lambda _repo, _hour: None, id="no-load-row"),
        pytest.param(
            lambda repo, hour: insert_other_source_load_row(repo.engine, hour, 25000.0),
            id="not-regional-snapshot-sum",
        ),
        pytest.param(
            lambda repo, hour: _observe(repo, [hour], subject="north"),
            id="not-nationwide",
        ),
    ],
)
def test_target_hour_without_a_valid_hourly_observation_is_not_paired(
    test_repo: TimeSeriesRepository, observe_other
) -> None:
    issued_at = datetime(2026, 11, 19, 10, 15)
    observed = datetime(2026, 11, 19, 11, 0)
    unobserved = datetime(2026, 11, 19, 12, 0)
    _issue(test_repo, issued_at, [observed, unobserved])
    _observe(test_repo, [observed])
    observe_other(test_repo, unobserved)

    assert [
        pair.target_hour
        for pair in test_repo.forecast_track_record_store.fetch_pairs(
            DYNAMIC_HORIZON_FORECAST, WINDOW, subject="nationwide"
        )
    ] == [observed]


def test_degraded_forecast_pairs_like_a_normal_one(test_repo: TimeSeriesRepository) -> None:
    target = datetime(2026, 11, 19, 12, 0)
    _issue(test_repo, datetime(2026, 11, 19, 10, 15), [target], status="degraded")
    _issue(test_repo, datetime(2026, 11, 19, 11, 15), [target], status="normal")
    _observe(test_repo, [target])

    pairs = test_repo.forecast_track_record_store.fetch_pairs(
        DYNAMIC_HORIZON_FORECAST, WINDOW, subject="nationwide"
    )

    assert [
        (pair.lead_time_hours, pair.predicted_load_mw, pair.actual_load_mw) for pair in pairs
    ] == [
        (2, 30000.0, 25000.0),
        (1, 30000.0, 25000.0),
    ]


def test_window_counts_its_first_target_hour_and_excludes_its_end_whatever_the_issue_time(
    test_repo: TimeSeriesRepository,
) -> None:
    """A step issued a week before the window still counts when its target hour is inside."""
    before_window = WINDOW_START - timedelta(hours=1)
    last_in_window = WINDOW_END - timedelta(hours=1)
    early_issue = WINDOW_START - timedelta(hours=166, minutes=45)
    _issue(test_repo, early_issue, [before_window, WINDOW_START])
    _issue(test_repo, last_in_window - timedelta(minutes=45), [last_in_window, WINDOW_END])
    _observe(test_repo, [before_window, WINDOW_START, last_in_window, WINDOW_END])

    assert _pairs(test_repo) == [
        (early_issue, WINDOW_START, 167),
        (last_in_window - timedelta(minutes=45), last_in_window, 1),
    ]


def test_pairs_keep_only_this_ml_task_and_this_prediction_subject(
    test_repo: TimeSeriesRepository,
) -> None:
    """Two tasks may issue at the same hour; pairing never mixes their steps or another subject's load."""
    issued_at = datetime(2026, 11, 19, 10, 15)
    target = datetime(2026, 11, 19, 11, 0)
    other_task = "evening_peak_forecast"
    test_repo.issued_forecast_store.insert(
        DYNAMIC_HORIZON_FORECAST,
        IssuedForecast(
            issued_at=issued_at,
            load_anchor=datetime(2026, 11, 19, 9, 0),
            status="normal",
            model_sha256="a" * 64,
            mlflow_model_version=None,
            steps=(IssuedForecastStep(target_hour=target, predicted_load_mw=30000.0),),
        ),
    )
    test_repo.issued_forecast_store.insert(
        other_task,
        IssuedForecast(
            issued_at=issued_at,
            load_anchor=datetime(2026, 11, 19, 9, 0),
            status="normal",
            model_sha256="b" * 64,
            mlflow_model_version=None,
            steps=(IssuedForecastStep(target_hour=target, predicted_load_mw=18000.0),),
        ),
    )
    _observe(test_repo, [target], subject="nationwide")
    _observe(test_repo, [target], subject="north")

    nationwide = test_repo.forecast_track_record_store.fetch_pairs(
        DYNAMIC_HORIZON_FORECAST, WINDOW, subject="nationwide"
    )
    north = test_repo.forecast_track_record_store.fetch_pairs(other_task, WINDOW, subject="north")

    assert [(pair.predicted_load_mw, pair.actual_load_mw) for pair in nationwide] == [
        (30000.0, 25000.0)
    ]
    assert [(pair.predicted_load_mw, pair.actual_load_mw) for pair in north] == [(18000.0, 25000.0)]
