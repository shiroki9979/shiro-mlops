"""Synthetic data and test models of the evaluation gate, shared by its tests and report scenarios.

``tests/scenarios/gate_reports.py`` runs against the ``shiro_mlops`` of another commit, which may
lack a name this tree has. So this module imports only what it uses, and never ``tests/helpers.py``,
which needs most of the package.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import text

from shiro_mlops.core.constants import NATIONWIDE_SUBJECT
from shiro_mlops.core.storage_time import to_storage_time
from shiro_mlops.data.hourly_actual_load_store import REGIONAL_SNAPSHOT_SUM_SOURCE
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.tasks.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.tasks.types.base import PredictionData
from tests.observations import canonical_observation_batch

ARTIFACTS = Path(__file__).parents[1] / "fixtures" / "artifacts"
HIGH_LOAD_ALERT = "high_load_alert"
LOAD_PATTERN_ANOMALY = "load_pattern_anomaly"
LAST_HOUR = datetime(2026, 11, 30, 23, 0)
AS_OF = LAST_HOUR + timedelta(minutes=30)
FULL_WINDOW_CUTOFF = AS_OF - timedelta(days=15)
HOURS_COVERING_THE_ALERT_LOOKBACK = 24 * 50
FIRST_LATE_HOUR = pd.Timestamp(AS_OF - timedelta(days=16))
"""Two days before the 14-day gate window starts, so no origin of it sees the change to late load."""

KnownAt = Callable[[pd.Timestamp], datetime]
"""When a load hour becomes known, by the hour."""


def trending_load(hours: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """A daily pattern on a rising trend, so the week-ago naive baseline misses by about 8%."""
    times = pd.date_range(end=LAST_HOUR, periods=hours, freq="h")
    daily = np.sin(2 * np.pi * times.hour / 24.0)
    load = pd.DataFrame(
        {"datetime": times, "load_mw": 30000.0 + 3000.0 * daily + 20.0 * np.arange(hours)}
    )
    weather = pd.DataFrame(
        {"datetime": times, "temperature": 28.0 + 4.0 * daily, "relative_humidity": 75.0}
    )
    return load, weather


def always_known(_hour: pd.Timestamp) -> datetime:
    """The write time of a load hour known at every issue time."""
    return datetime(2000, 1, 1)


def on_schedule(hour: pd.Timestamp) -> datetime:
    """The derivation schedule writes the load of hour ``hh`` at ``(hh+1):05``.

    At an issue time ``hh:15`` the newest known load hour is therefore ``hh-1``, not ``hh``.
    """
    return hour + timedelta(hours=1, minutes=5)


def four_hours_late(hour: pd.Timestamp) -> datetime:
    """Later than serving accepts, so every load anchor is stale."""
    return hour + timedelta(hours=4)


def late(known_at: KnownAt) -> KnownAt:
    """``known_at`` for the hours after ``FIRST_LATE_HOUR``; earlier ones are always known."""
    return lambda hour: known_at(hour) if hour > FIRST_LATE_HOUR else always_known(hour)


def outage(start: datetime, end: datetime) -> KnownAt:
    """Load from ``start`` is known only once the outage is over at ``end``, all at once."""
    return lambda hour: end if start <= hour < end else always_known(hour)


def backfilled(at: datetime) -> KnownAt:
    """No load is known before ``at``; hours after it are known on schedule."""
    return lambda hour: max(at, on_schedule(hour))


def seed_load(
    repository: TimeSeriesRepository,
    load: pd.DataFrame,
    known_at: KnownAt = always_known,
) -> None:
    """Persist ``load``, each hour known from ``known_at(hour)``.

    Written as SQL because the store of an older commit takes the knowledge time differently.
    """
    records = [
        {
            "time": to_storage_time(hour),
            "subject": NATIONWIDE_SUBJECT,
            "load_mw": float(load_mw),
            "source": REGIONAL_SNAPSHOT_SUM_SOURCE,
            "created_at": to_storage_time(known_at(hour)),
        }
        for hour, load_mw in zip(load["datetime"], load["load_mw"], strict=True)
    ]
    with repository.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO raw_taipower_load (time, subject, load_mw, source, created_at) "
                "VALUES (:time, :subject, :load_mw, :source, :created_at)"
            ),
            records,
        )


def seed_weather(repository: TimeSeriesRepository, weather: pd.DataFrame) -> None:
    """Persist ``weather`` as the observations of Taipei's station, known at every issue time.

    The knowledge time is set again as SQL because the store of an older commit stamps the
    present instead of the batch's fetch time.
    """
    repository.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    with repository.engine.begin() as connection:
        connection.execute(
            text("UPDATE raw_cwa_station_observation SET created_at = :known_at"),
            {"known_at": to_storage_time(datetime(2000, 1, 1))},
        )


def declaration_for(task_type: str, task_id: str, cutoff: datetime) -> Declaration:
    """The golden artifact's declaration of ``task_type``, as ``task_id`` trained up to ``cutoff``."""
    golden = ARTIFACTS / task_type / "format_v1" / DECLARATION_FILE
    declaration = Declaration.from_json(golden.read_text(encoding="utf-8"))
    return declaration.model_copy(update={"task_id": task_id, "training_cutoff": cutoff})


@dataclass(frozen=True)
class ScaledActual:
    """Predicts the persisted actual load of each weather hour times ``factor``."""

    actual: pd.Series
    factor: float

    def predict(self, data: PredictionData) -> pd.DataFrame:
        hours = pd.DatetimeIndex(pd.to_datetime(data.weather["datetime"]))
        return pd.DataFrame(
            {
                "datetime": hours,
                "predicted_load_mw": self.actual.reindex(hours).to_numpy() * self.factor,
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


@dataclass(frozen=True)
class NeverHighLoad:
    """Never alerts: every hour is predicted below the threshold."""

    def predict(self, data: PredictionData) -> pd.DataFrame:
        hours = pd.DatetimeIndex(pd.to_datetime(data.weather["datetime"]))
        return pd.DataFrame(
            {
                "datetime": hours,
                "is_high_load": False,
                "probability": 0.0,
                "threshold_mw": 30000.0,
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")


@dataclass(frozen=True)
class DayOverDayJump:
    """Flags the window ending at the anchor when its load moved over 5% from a day earlier."""

    def predict(self, data: PredictionData) -> pd.DataFrame:
        load = data.load_history.sort_values("datetime")["load_mw"].to_numpy()
        jump = abs(load[-1] / load[-25] - 1.0)
        return pd.DataFrame(
            {
                "datetime": [data.anchor],
                "anomaly_score": [jump],
                "is_anomaly": [jump > 0.05],
                "threshold": [0.05],
            }
        )

    def save(self, directory: Path) -> None:
        raise AssertionError("the gate never saves a model")
