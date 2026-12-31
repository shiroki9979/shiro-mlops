"""An issued forecast: the immutable record of one scheduled dynamic horizon forecast (ADR-0013).

All times are Taiwan-local naive datetimes. The issue time is the schedule tick
and the forecast's ``as_of``; the load anchor is the latest actual load hour the
recursion started from. Steps are every hour the model produced, unfiltered.
``status`` is the forecast mode (預報運行狀態, GLOSSARY) and only ever holds a
``ForecastMode`` member, whether built by the issuing asset or read from the database.
``import_state`` keeps how far each raw-response source had been imported at the issue, since
nothing can rebuild that afterwards (ADR-0021 §2.5).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from shiro_mlops.core.sha256 import is_sha256
from shiro_mlops.data.weather_resolution import ForecastMode


@dataclass(frozen=True)
class IssuedForecastStep:
    """The predicted load for one target hour."""

    target_hour: datetime
    predicted_load_mw: float


@dataclass(frozen=True)
class SourceAtIssue:
    """One source's import state (匯入狀態) and watermark (匯入水位) when a forecast was issued.

    ``state`` is a ``shiro_mlops.raw_import.status.ImportState`` value, ``None`` for a source
    never imported; ``watermark`` is ``None`` when none of its objects were.
    """

    source_id: str
    state: str | None
    watermark: datetime | None


@dataclass(frozen=True)
class IssuedForecast:
    """One issue time's forecast and the model version that produced it.

    ``model_sha256`` identifies the loaded model without MLflow;
    ``mlflow_model_version`` is only a note and may be ``None``. ``import_state`` holds every
    source of the source list; ``None`` where importing was not enabled, and on forecasts
    issued before it was recorded.
    """

    issued_at: datetime
    load_anchor: datetime
    status: ForecastMode
    model_sha256: str
    mlflow_model_version: str | None
    steps: tuple[IssuedForecastStep, ...]
    import_state: tuple[SourceAtIssue, ...] | None = None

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
