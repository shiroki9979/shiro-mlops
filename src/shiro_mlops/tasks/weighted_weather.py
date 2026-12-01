"""Weighted weather (GLOSSARY, ADR-0012): one value per field from every weather reference point.

The runner owns weighting as a shared component (ADR-0009), so task types keep
receiving a single ``datetime`` + weather fields frame. Each value is the weighted
sum over all reference points at the same hour; an hour any point lacks has no
weighted value. Beside it, every hour keeps each point's own value and source
(``PointInput``), which the API echoes as the item's ``inputs``. Forecast resolutions only exist complete: a point with no forecast
nor fallback is refused upstream, never dropped with the rest reweighted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd

from shiro_mlops.core.constants import DATETIME_COL
from shiro_mlops.data.weather_resolution import (
    ForecastMode,
    WeatherResolution,
    WeatherValueSource,
    forecast_mode,
)


@dataclass(frozen=True)
class PointInput:
    """One reference point's value of one weather field at one hour, and where it came from.

    ``value`` is ``None`` when that point has no value for the field at that hour.
    """

    value: float | None
    source: WeatherValueSource


HourInputs = Mapping[str, Mapping[str, PointInput]]
"""One hour's inputs: weather field → reference point alias → value and source."""


@dataclass(frozen=True)
class WeightedWeather:
    """Hourly weighted weather and, row by row, each field's input at every reference point."""

    dataframe: pd.DataFrame
    inputs: tuple[HourInputs, ...]

    @property
    def mode(self) -> ForecastMode:
        """The forecast mode the sources at every reference point imply (ADR-0012)."""
        return forecast_mode([_sources(hour) for hour in self.inputs])

    def rows(self, positions: Sequence[int]) -> tuple[HourInputs, ...]:
        """The inputs of the rows at ``positions``, in that order."""
        return tuple(self.inputs[position] for position in positions)


@dataclass(frozen=True)
class PointWeather:
    """One reference point's observations with its alias and weight."""

    alias: str
    weight: float
    weather: pd.DataFrame


@dataclass(frozen=True)
class PointResolution:
    """One reference point's forecast resolution with its alias and weight."""

    alias: str
    weight: float
    resolution: WeatherResolution


def weighted_observations(points: Sequence[PointWeather], fields: Sequence[str]) -> pd.DataFrame:
    """Weighted observations on the union of observed hours, as ``datetime`` + ``fields``.

    Points are matched on the exact observation hour; where any point lacks a
    field, that field has no weighted value, and task types apply their own
    rules for missing weather.
    """
    columns = list(fields)
    weighted: pd.DataFrame | None = None
    for point in points:
        values = (
            point.weather.drop_duplicates(DATETIME_COL, keep="last")
            .set_index(DATETIME_COL)[columns]
            .apply(pd.to_numeric, errors="coerce")
        )
        contribution = values * point.weight
        weighted = contribution if weighted is None else weighted + contribution
    if weighted is None or weighted.empty:
        return pd.DataFrame(columns=[DATETIME_COL, *columns])
    weighted = weighted.sort_index()
    weighted.index.name = DATETIME_COL
    return weighted.reset_index()


def weighted_resolution(
    points: Sequence[PointResolution], fields: Sequence[str]
) -> WeightedWeather:
    """Combine per-point forecast resolutions over the same hours into weighted weather.

    Every point's sources are kept, so a substitute at any point degrades the whole result.
    """
    hours = pd.to_datetime(points[0].resolution.dataframe[DATETIME_COL]).to_numpy()
    for point in points[1:]:
        # 逐列相加前確認各點解析的是同一組小時，避免不同小時的值被靜默相加。
        if not (pd.to_datetime(point.resolution.dataframe[DATETIME_COL]).to_numpy() == hours).all():
            raise ValueError(f"{point.alias} resolved different hours than {points[0].alias}")
    combined = pd.DataFrame({DATETIME_COL: hours})
    for field in fields:
        combined[field] = sum(
            point.weight * point.resolution.dataframe[field].astype(float).to_numpy()
            for point in points
        )
    inputs = tuple(
        {
            field: {
                point.alias: PointInput(
                    _value(point.resolution.dataframe[field].iloc[hour]),
                    point.resolution.sources[hour][field],
                )
                for point in points
            }
            for field in fields
        }
        for hour in range(len(combined))
    )
    return WeightedWeather(combined, inputs)


def point_values_at(
    points: Sequence[PointWeather], fields: Sequence[str], hours: pd.Series
) -> tuple[dict[str, dict[str, float | None]], ...]:
    """Each point's own observed value of every field at each of ``hours``, field → alias → value."""
    wanted = pd.DatetimeIndex(pd.to_datetime(hours)).as_unit("ns")
    by_point = {}
    for point in points:
        observed = point.weather.drop_duplicates(DATETIME_COL, keep="last")
        values = observed[list(fields)].apply(pd.to_numeric, errors="coerce")
        values.index = pd.DatetimeIndex(pd.to_datetime(observed[DATETIME_COL])).as_unit("ns")
        by_point[point.alias] = values.reindex(wanted)
    return tuple(
        {
            field: {alias: _value(values[field].iloc[row]) for alias, values in by_point.items()}
            for field in fields
        }
        for row in range(len(hours))
    )


def _sources(hour: HourInputs) -> dict[str, dict[str, WeatherValueSource]]:
    return {
        field: {alias: point.source for alias, point in by_alias.items()}
        for field, by_alias in hour.items()
    }


def _value(value: Any) -> float | None:
    return None if pd.isna(value) else float(value)
