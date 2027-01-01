"""A source database written with the knowledge times the platform gives its rows.

Each load hour is known 65 minutes after it starts (derived at :05 of the next hour) and
each forecast version 30 minutes after its issue, so an origin at HH:15 knows load
through HH-1:00. Forecast versions carry the observed weather and come every six hours,
except the two in ``MISSED_ISSUES``.
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from lab.backtest import recursive_regression_params
from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.data.cwa_client import DEFAULT_CWA_LOCATIONS
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.runner import TaskRuntime
from sqlalchemy import create_engine
from tests.helpers import (
    canonical_observation_batch,
    fixture_clock,
    forecast_release,
    hourly_load_with_weather,
    task_runtime,
    township_forecast,
)

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
HOURS = 24 * 12
FIRST_ISSUE = datetime(2026, 9, 18, 0, 0)
MISSED_ISSUES = {datetime(2026, 9, 19, 18), datetime(2026, 9, 20, 0)}
LOAD_KNOWN_AFTER = timedelta(minutes=65)
FORECAST_KNOWN_AFTER = timedelta(minutes=30)
FORECAST_SPAN_HOURS = 48


def fast_backtest_task() -> TaskDefinition:
    """The shipped task with few trees and nine days of minimum history."""
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    shipped_params = recursive_regression_params(shipped)
    params = shipped_params.model_copy(
        update={"model": shipped_params.model.model_copy(update={"n_estimators": 15})}
    )
    policies = require_training(shipped).policies.model_copy(update={"min_training_hours": 24 * 9})
    return replace_training(shipped, params=params, policies=policies)


def runtime_over(path: Path) -> TaskRuntime:
    return task_runtime(TimeSeriesRepository(engine=create_engine(f"sqlite:///{path}")))


def _at(instant: datetime) -> Callable[[], datetime]:
    return lambda: instant


def build_source(
    path: Path,
    *,
    changed_after: pd.Timestamp | None = None,
    missing_load_hour: pd.Timestamp | None = None,
    hours: int = HOURS,
) -> TaskRuntime:
    """Write load, observations and forecast versions with the knowledge times the platform gives them.

    ``changed_after`` multiplies every load hour and raises every forecast temperature
    that becomes known after it, leaving what was known by then untouched.
    ``missing_load_hour`` is never derived. ``hours`` load hours end at ``LAST_HOUR``.
    """
    engine = create_engine(f"sqlite:///{path}")
    ensure_timescale_hypertables(engine)
    load, weather = hourly_load_with_weather(hours, LAST_HOUR)
    for hour, load_mw in zip(load["datetime"], load["load_mw"], strict=True):
        if hour == missing_load_hour:
            continue
        known_at = hour + LOAD_KNOWN_AFTER
        if changed_after is not None and known_at > changed_after:
            load_mw *= 3
        HourlyActualLoadStore(engine, clock=_at(known_at)).write(
            pd.DataFrame({"datetime": [hour], "load_mw": [load_mw]})
        )
    CWAWeatherStore(engine, clock=fixture_clock).upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    truth = weather.set_index("datetime")
    for issued_at in pd.date_range(FIRST_ISSUE, LAST_HOUR, freq="6h"):
        if issued_at in MISSED_ISSUES:
            continue
        known_at = issued_at + FORECAST_KNOWN_AFTER
        shift = 15.0 if changed_after is not None and known_at > changed_after else 0.0
        valid = pd.date_range(issued_at, periods=FORECAST_SPAN_HOURS, freq="h")
        rows = tuple(
            replace(
                township_forecast(
                    moment,
                    float(truth["temperature"].get(moment, 28.0)) + shift,
                    relative_humidity_pct=float(truth["relative_humidity"].get(moment, 75.0)),
                ),
                geocode=DEFAULT_CWA_LOCATIONS["Taipei"].geocode,
            )
            for moment in valid
        )
        CWAWeatherStore(engine, clock=_at(known_at)).upsert_cwa_forecast_releases(
            [forecast_release(issued_at, rows)]
        )
    return runtime_over(path)
