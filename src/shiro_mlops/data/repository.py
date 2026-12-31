"""Composition root of the time-series stores: one engine, one schema init, one store per concept.

The root reads and writes nothing itself. Callers take only the store they use, and
import each store class from that store's own module.
"""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.forecast_track_record import ForecastTrackRecordStore
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.issued_forecast_repository import IssuedForecastRepository
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.data.taipower_supply_demand_repository import (
    TaipowerSupplyDemandRepository,
)
from shiro_mlops.data.taipower_unit_generation_repository import (
    TaipowerUnitGenerationRepository,
)


class TimeSeriesRepository:
    """The Dagster ``time_series_repo`` resource and the API's startup root.

    Hands out the hourly actual load, CWA weather, the three Taipower snapshot,
    issued forecast and forecast track-record stores, all on ``engine``; none of
    them initializes the schema again.
    """

    def __init__(
        self,
        engine: Engine | None = None,
        uri: str | None = None,
        auto_init: bool = True,
        clock: Callable[[], datetime] = taiwan_now,
    ) -> None:
        """Open or adopt one engine, optionally ensure the schema, and build every store on it.

        Parameters
        ----------
        engine : Engine | None
            Optional pre-configured SQLAlchemy Engine.
        uri : str | None
            Optional database URI string.
        auto_init : bool
            Whether to ensure tables and hypertables exist on initialization. Defaults to True.
        clock : Callable[[], datetime]
            The Taiwan-local instant the hourly actual load store stamps as ``created_at``,
            the knowledge time of the rows it first writes. Defaults to now. The ingestion
            stores take each response's fetch time from their caller instead.
        """
        if engine is not None:
            self.engine = engine
        elif uri is not None:
            self.engine = get_timescale_engine(uri=uri)
        else:
            self.engine = get_timescale_engine()

        if auto_init:
            ensure_timescale_hypertables(self.engine)

        self.supply_demand_store = TaipowerSupplyDemandRepository(
            engine=self.engine, auto_init=False
        )
        self.regional_supply_demand_store = TaipowerRegionalSupplyDemandRepository(
            engine=self.engine, auto_init=False
        )
        self.unit_generation_store = TaipowerUnitGenerationRepository(
            engine=self.engine, auto_init=False
        )
        self.issued_forecast_store = IssuedForecastRepository(engine=self.engine, auto_init=False)
        self.hourly_actual_load_store = HourlyActualLoadStore(self.engine, clock=clock)
        self.cwa_weather_store = CWAWeatherStore(self.engine)
        self.forecast_track_record_store = ForecastTrackRecordStore(self.engine)
