"""The feature vocabulary: kinds of feature a declaration's recipe may name (ADR-0019 §2.3).

Each kind is computed by one function of ``features/transformers.py``, which research
training and serving both call. A kind's parameters are its recipe, never estimator
hyperparameters. Each task type declares which kinds it can interpret. Names are
contracts: once an artifact the platform stores names a kind, its meaning never
changes; a corrected computation takes a new name (``load_rolling_v2``), the old name
keeps serving the artifacts that use it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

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


@dataclass(frozen=True)
class FeatureKind:
    """One kind of the vocabulary: its name, parameter schema and meaning."""

    name: str
    params_model: type[BaseModel]
    meaning: str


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

FEATURE_KINDS: Mapping[str, FeatureKind] = MappingProxyType(
    {kind.name: kind for kind in (CALENDAR, DAY_OFF, WEATHER, LOAD_LAG, LOAD_ROLLING)}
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
