"""The input catalog: raw inputs the platform can supply to a model (ADR-0019 §2.3).

A declaration's inputs may name only entries listed here. An entry joins only when the
whole serving path supplies it: forecast, forecast release fallback and degradation.
Being ingested is not enough; the CWA forecast carries seven fields, but station
observations stand in for only temperature and relative humidity. Names are contracts:
once an artifact the platform stores names one, its meaning never changes; a changed
meaning takes a new name.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import TYPE_CHECKING, Literal, get_args

from shiro_mlops.core.config import settings

if TYPE_CHECKING:
    from shiro_mlops.data.cwa_client import CWALocation


class WeatherInput(Enum):
    """Weather modes: whether a model consumes forecast or observed weather when predicting."""

    FORECAST = "forecast"
    OBSERVED = "observed"


SERIES: Mapping[str, frozenset[str]] = {"hourly_actual_load": frozenset({"nationwide"})}
"""Target series → the subjects the platform derives it for."""

WeatherField = Literal["temperature", "relative_humidity"]
WEATHER_FIELDS: frozenset[str] = frozenset(get_args(WeatherField))
"""Weather fields with forecast, release fallback and observed degradation all in place."""

TAIWAN_HOLIDAYS = "taiwan_holidays"
CALENDARS: frozenset[str] = frozenset({TAIWAN_HOLIDAYS})
"""Calendars: Taiwan's office calendar, for the day-off feature (放假日)."""


def reference_points() -> Mapping[str, CWALocation]:
    """Weather reference points: the locations the CWA ingestion is configured to fetch."""
    # WHY-NOT(settings): 代表點目錄即擷取設定（CWA_LOCATION_ALLOWLIST），另存一份會與實際擷取的地點不一致。
    return settings.cwa_locations
