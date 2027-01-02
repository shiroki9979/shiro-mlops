"""The feature vocabulary: kinds of feature a declaration's recipe may name (ADR-0019 §2.3).

Each kind is computed by one function in ``src/``, which research training and serving
both call: ``src/shiro_mlops/features/transformers.py`` for the target-hour kinds, the task type that
interprets them for the anchor and window kinds. A kind's parameters are its recipe, never estimator
hyperparameters. Each task type declares which kinds it can interpret. Names are
contracts: once an artifact the platform stores names a kind, its meaning never
changes; a corrected computation takes a new name (``load_rolling_v2``), the old name
keeps serving the artifacts that use it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PositiveInt


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NoParams(_Params):
    """A kind without parameters."""


class LoadLagParams(_Params):
    hours: list[PositiveInt] = Field(min_length=1)


class LoadRollingParams(_Params):
    windows: list[PositiveInt] = Field(min_length=1)


class WeatherParams(_Params):
    fields: list[str] = Field(min_length=1)


class LoadWindowParams(_Params):
    hours: PositiveInt


P_co = TypeVar("P_co", bound=BaseModel, covariant=True)


@dataclass(frozen=True)
class FeatureKind(Generic[P_co]):
    """One kind of the vocabulary: its name, parameter schema and meaning."""

    name: str
    params_model: type[P_co]
    meaning: str

    def params_in(self, declared: Mapping[str, BaseModel]) -> P_co | None:
        """This kind's validated parameters among a recipe's (``None`` when not declared).

        ``TypeError`` when ``declared`` holds parameters of another schema under this name.
        """
        params = declared.get(self.name)
        if params is None:
            return None
        if not isinstance(params, self.params_model):
            raise TypeError(
                f"feature kind {self.name!r} holds {type(params).__name__}, "
                f"not {self.params_model.__name__}"
            )
        return params

    def required_in(self, declared: Mapping[str, BaseModel]) -> P_co:
        """This kind's validated parameters among a recipe's; ``KeyError`` when not declared."""
        params = self.params_in(declared)
        if params is None:
            raise KeyError(f"feature kind {self.name!r} is not declared")
        return params


CALENDAR = FeatureKind(
    "calendar",
    NoParams,
    "hour, dayofweek, month, is_weekend, hour_sin and hour_cos of the target hour",
)
DAY_OFF = FeatureKind(
    "day_off", NoParams, "is_day_off: the target hour's date is a day off (放假日) in Taiwan"
)
WEATHER = FeatureKind("weather", WeatherParams, "each weighted weather field at the target hour")
LOAD_LAG = FeatureKind(
    "load_lag", LoadLagParams, "load_mw_lag_<h>: the load exactly h hours earlier, else missing"
)
LOAD_ROLLING = FeatureKind(
    "load_rolling",
    LoadRollingParams,
    "load_mw_rolling_mean_<w> and load_mw_rolling_std_<w>: mean and sample standard "
    "deviation (0 for one observation) of the observed load in [hour - w, hour)",
)

ANCHOR_LOAD = FeatureKind("anchor_load", NoParams, "anchor_load_mw: the load at the anchor hour")
ANCHOR_LOAD_LAG = FeatureKind(
    "anchor_load_lag",
    LoadLagParams,
    "load_mw_lag_<h>: the load exactly h hours before the anchor, else missing",
)
ANCHOR_LOAD_ROLLING = FeatureKind(
    "anchor_load_rolling",
    LoadRollingParams,
    "load_mw_rolling_mean_<w> and load_mw_rolling_std_<w>: mean and sample standard "
    "deviation (0 for one observation) of the observed load in (anchor - w, anchor]",
)
ANCHOR_HIGH_LOAD_THRESHOLD = FeatureKind(
    "anchor_high_load_threshold",
    NoParams,
    "threshold_mw: the high_load_alert output contract's high-load threshold at the anchor",
)
LEAD_HOURS = FeatureKind("lead_hours", NoParams, "lead_hours: hours from the anchor to the target")
LOAD_WINDOW = FeatureKind(
    "load_window",
    LoadWindowParams,
    "load_mw_t-<k> for k = hours - 1 .. 0: the load at each hour of the window of that many "
    "hours ending at the scored hour; a window missing any hour is not scored",
)
WEATHER_WINDOW = FeatureKind(
    "weather_window",
    WeatherParams,
    "<field>_t-<k>: each observed weighted weather field at each hour of the load window, "
    "carried forward at most 2 hours; a longer gap leaves the window unscored",
)
WEEKEND_WINDOW = FeatureKind(
    "weekend_window", NoParams, "is_weekend_t-<k>: each hour of the load window is a weekend"
)
WINDOW_END_CYCLE = FeatureKind(
    "window_end_cycle",
    NoParams,
    "hour_sin, hour_cos, dayofweek_sin and dayofweek_cos of the window's end hour",
)

FEATURE_KINDS: Mapping[str, FeatureKind[BaseModel]] = MappingProxyType(
    {
        kind.name: kind
        for kind in (
            CALENDAR,
            DAY_OFF,
            WEATHER,
            LOAD_LAG,
            LOAD_ROLLING,
            ANCHOR_LOAD,
            ANCHOR_LOAD_LAG,
            ANCHOR_LOAD_ROLLING,
            ANCHOR_HIGH_LOAD_THRESHOLD,
            LEAD_HOURS,
            LOAD_WINDOW,
            WEATHER_WINDOW,
            WEEKEND_WINDOW,
            WINDOW_END_CYCLE,
        )
    }
)


class UnknownFeatureKindError(LookupError):
    """A recipe names a kind that is not in the feature vocabulary."""


def feature_params(kind: str, params: Mapping[str, Any]) -> BaseModel:
    """Validate ``params`` against the kind's schema; ``pydantic.ValidationError`` when they do not fit."""
    try:
        feature_kind = FEATURE_KINDS[kind]
    except KeyError:
        raise UnknownFeatureKindError(
            f"Unknown feature kind {kind!r}; the vocabulary has {sorted(FEATURE_KINDS)}"
        ) from None
    return feature_kind.params_model.model_validate(dict(params))
