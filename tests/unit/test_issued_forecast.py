"""Issued forecast owns forecast steps and lead time (GLOSSARY 提前時數)."""

from datetime import datetime, timedelta

import pandas as pd

from shiro_mlops.core.constants import DATETIME_COL
from shiro_mlops.data.issued_forecast import (
    IssuedForecast,
    IssuedForecastStep,
    issued_forecast_from_prediction,
    lead_time_hours,
)
from shiro_mlops.data.weather_resolution import ForecastMode

ISSUED_AT = datetime(2026, 11, 20, 10, 15)
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
MODEL_SHA256 = "a" * 64


def _forecast(*target_hours: datetime) -> IssuedForecast:
    return IssuedForecast(
        issued_at=ISSUED_AT,
        load_anchor=LOAD_ANCHOR,
        status=ForecastMode.NORMAL,
        model_sha256=MODEL_SHA256,
        mlflow_model_version=None,
        steps=tuple(
            IssuedForecastStep(target_hour=hour, predicted_load_mw=30000.0 + index)
            for index, hour in enumerate(target_hours)
        ),
    )


def test_load_origin_behind_the_issue_time_drops_hours_not_after_it() -> None:
    """Anchor 09:00, issued 10:15: 10:00 is stored but is not a forecast; 11:00 is lead 1."""
    forecast = _forecast(
        datetime(2026, 11, 20, 10, 0),
        datetime(2026, 11, 20, 11, 0),
        datetime(2026, 11, 20, 12, 0),
    )

    assert [step.target_hour for step in forecast.steps] == [
        datetime(2026, 11, 20, 10, 0),
        datetime(2026, 11, 20, 11, 0),
        datetime(2026, 11, 20, 12, 0),
    ]
    assert [step.target_hour for step in forecast.forecast_steps()] == [
        datetime(2026, 11, 20, 11, 0),
        datetime(2026, 11, 20, 12, 0),
    ]
    assert lead_time_hours(ISSUED_AT, datetime(2026, 11, 20, 10, 0)) is None
    assert lead_time_hours(ISSUED_AT, datetime(2026, 11, 20, 11, 0)) == 1
    assert lead_time_hours(ISSUED_AT, datetime(2026, 11, 21, 10, 0)) == 24


def test_issued_forecast_is_built_from_the_load_curve_prediction_fields() -> None:
    predictions = pd.DataFrame(
        {
            DATETIME_COL: [LOAD_ANCHOR + timedelta(hours=hour) for hour in range(1, 4)],
            "predicted_load_mw": [30100.0, 30200.0, 30300.0],
        }
    )

    forecast = issued_forecast_from_prediction(
        ISSUED_AT,
        load_anchor=LOAD_ANCHOR,
        status=ForecastMode.DEGRADED,
        model_sha256=MODEL_SHA256,
        mlflow_model_version="3",
        predictions=predictions,
    )

    assert forecast.issued_at == ISSUED_AT
    assert forecast.load_anchor == LOAD_ANCHOR
    assert forecast.status is ForecastMode.DEGRADED
    assert forecast.model_sha256 == MODEL_SHA256
    assert forecast.mlflow_model_version == "3"
    assert forecast.steps == (
        IssuedForecastStep(datetime(2026, 11, 20, 10, 0), 30100.0),
        IssuedForecastStep(datetime(2026, 11, 20, 11, 0), 30200.0),
        IssuedForecastStep(datetime(2026, 11, 20, 12, 0), 30300.0),
    )
