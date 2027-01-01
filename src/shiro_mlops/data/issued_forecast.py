"""An issued forecast: the immutable record of one scheduled dynamic horizon forecast (ADR-0013).

All times are Taiwan-local naive datetimes. The issue time is the schedule tick
and the forecast's ``as_of``; the load anchor is the latest actual load hour the
recursion started from. Steps are every hour the model produced, unfiltered.
``forecast_steps`` and ``lead_time_hours`` apply GLOSSARY 提前時數: a target hour
not after the issue time is not a forecast, and a partial hour counts as one.
``status`` is the forecast mode (預報運行狀態, GLOSSARY) and only ever holds a
``ForecastMode`` member, whether built by the issuing asset or read from the database.
``import_state`` keeps how far each raw-response source had been imported at the issue, since
nothing can rebuild that afterwards (ADR-0021 §2.5).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

import pandas as pd

from shiro_mlops.core.constants import DATETIME_COL
from shiro_mlops.core.sha256 import is_sha256
from shiro_mlops.data.weather_resolution import ForecastMode

# WHY-NOT(PREDICTION_COL): contracts.output_contracts imports sklearn; this module is
# imported by the repository and the forecast view, which must stay free of that.
PREDICTION_COL = "predicted_load_mw"
_ONE_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class IssuedForecastStep:
    """The predicted load for one target hour."""

    target_hour: datetime
    predicted_load_mw: float


@dataclass(frozen=True)
class SourceAtIssue:
    """One source's import state (匯入狀態) and watermark (匯入水位) when a forecast was issued.

    ``state`` is a ``shiro_mlops.raw_import.status.ReportedImportState`` value; ``watermark`` is
    ``None`` when none of the source's objects was imported.
    """

    source_id: str
    state: str
    watermark: datetime | None


@dataclass(frozen=True)
class ImportAtIssue:
    """How the issue's own import ended, and every source as it stood by then.

    ``outcome`` is a ``shiro_mlops.raw_import.status.AttemptOutcome`` value. Unless it is
    ``completed`` that import did not judge every source, and a state in ``sources`` may be what
    an earlier import left.
    """

    outcome: str
    sources: tuple[SourceAtIssue, ...]


@dataclass(frozen=True)
class IssuedForecast:
    """One issue time's forecast and the model version that produced it.

    ``model_sha256`` identifies the loaded model without MLflow;
    ``mlflow_model_version`` is only a note and may be ``None``. ``import_state`` covers every
    source of the source list; ``None`` where importing was not enabled, and on forecasts
    issued before it was recorded.
    """

    issued_at: datetime
    load_anchor: datetime
    status: ForecastMode
    model_sha256: str
    mlflow_model_version: str | None
    steps: tuple[IssuedForecastStep, ...]
    import_state: ImportAtIssue | None = None

    def forecast_steps(self) -> tuple[IssuedForecastStep, ...]:
        """Steps whose target hour is after the issue time, in stored order."""
        return tuple(
            step
            for step in self.steps
            if lead_time_hours(self.issued_at, step.target_hour) is not None
        )

    def __post_init__(self) -> None:
        try:
            status = ForecastMode(self.status)
        except ValueError as error:
            raise ValueError(
                f"Issued forecast status must be one of {[mode.value for mode in ForecastMode]}, "
                f"got {self.status!r}"
            ) from error
        object.__setattr__(self, "status", status)
        if not is_sha256(self.model_sha256):
            raise ValueError(
                f"model_sha256 must be a 64-character lowercase hex digest, "
                f"got {self.model_sha256!r}"
            )


def lead_time_hours(issued_at: datetime, target_hour: datetime) -> int | None:
    """Hours from the issue time to the target hour, a partial hour counting as one.

    ``None`` when the target hour is not after the issue time: that hour is not a forecast.
    """
    if target_hour <= issued_at:
        return None
    return math.ceil((target_hour - issued_at) / _ONE_HOUR)


def issued_forecast_from_prediction(
    issued_at: datetime,
    *,
    load_anchor: datetime,
    status: ForecastMode,
    model_sha256: str,
    mlflow_model_version: str | None,
    predictions: pd.DataFrame,
    import_state: ImportAtIssue | None = None,
) -> IssuedForecast:
    """Keep every load-curve hour the model produced, unfiltered and without weather."""
    return IssuedForecast(
        issued_at=issued_at,
        load_anchor=load_anchor,
        status=status,
        model_sha256=model_sha256,
        mlflow_model_version=mlflow_model_version,
        steps=tuple(
            IssuedForecastStep(
                target_hour=_as_datetime(target_hour),
                predicted_load_mw=float(load_mw),
            )
            for target_hour, load_mw in zip(
                predictions[DATETIME_COL],
                predictions[PREDICTION_COL],
                strict=True,
            )
        ),
        import_state=import_state,
    )


def _as_datetime(moment: datetime | pd.Timestamp) -> datetime:
    return moment.to_pydatetime() if isinstance(moment, pd.Timestamp) else moment
