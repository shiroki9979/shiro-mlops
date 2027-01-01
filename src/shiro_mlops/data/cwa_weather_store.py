"""The CWA weather store: canonical station observations and township forecast vintages.

One observation batch, its header and station rows, is written in one transaction, and
so is every product of one forecast ingestion run. Callers pass and receive
observation, issue and validity instants in Taiwan-local time.
A row's values come from the response fetched last and its ``created_at``, the knowledge time
(知悉時間, ADR-0018), from the one fetched first (src/shiro_mlops/data/fetched_table.py). The
prediction input reads take a required ``known_by`` and keep only rows known by then, while
``None`` reads every row, as training does.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.constants import LOCATION_COL, RELATIVE_HUMIDITY_COL, TEMPERATURE_COL
from shiro_mlops.core.storage_time import (
    from_storage_time,
    from_storage_time_series,
    known_by_condition,
    to_storage_time,
    to_storage_time_or_none,
)
from shiro_mlops.data.cwa_client import (
    CWAForecastRelease,
    CWALocation,
    CWAObservationBatch,
)
from shiro_mlops.data.fetched_table import FetchedTable
from shiro_mlops.data.repository_utils import serialize_optional_raw_payload, serialize_raw_payload

FORECAST_ROW_COLUMNS = [
    "dataset_id",
    "issued_at",
    "source_updated_at",
    "valid_from",
    "valid_to",
    "geocode",
    "location_name",
    "temperature_c",
    "dew_point_c",
    "apparent_temperature_c",
    "relative_humidity_pct",
    "probability_of_precipitation_pct",
    "wind_speed_m_s",
    "wind_direction",
    "created_at",
]
FORECAST_TIME_COLUMNS = ("issued_at", "source_updated_at", "valid_from", "valid_to")
PREDICTION_INPUT_COLUMNS = ("temperature_c", "relative_humidity_pct")

_OBSERVATION_BATCH = FetchedTable(
    name="raw_cwa_observation_batch",
    key=("fetched_at",),
    values=("missing_station_ids", "raw_payload"),
)
_STATION_OBSERVATION = FetchedTable(
    name="raw_cwa_station_observation",
    key=("observed_at", "station_id"),
    values=(
        "station_name",
        "town_code",
        "air_pressure_hpa",
        "precipitation_mm",
        "wind_speed_m_s",
        "wind_direction_deg",
    ),
    latest_non_null=PREDICTION_INPUT_COLUMNS,
)
_FORECAST_RELEASE = FetchedTable(
    name="raw_cwa_forecast_release",
    key=("dataset_id", "issued_at", "source_updated_at"),
    values=("missing_geocodes", "raw_payload"),
)
_TOWNSHIP_FORECAST = FetchedTable(
    name="raw_cwa_township_forecast",
    key=("dataset_id", "issued_at", "source_updated_at", "valid_from", "valid_to", "geocode"),
    values=(
        "location_name",
        "temperature_c",
        "dew_point_c",
        "apparent_temperature_c",
        "relative_humidity_pct",
        "probability_of_precipitation_pct",
        "wind_speed_m_s",
        "wind_direction",
    ),
)


@dataclass(frozen=True)
class ObservationBatchWrite:
    """How one observation batch's station rows met the rows already stored.

    A row counts as overwritten when its key was stored and this write changed a prediction
    input column; a value fetched before the stored one changes nothing. An empty value never
    replaces a stored one, so an observation column changes either from empty to a value or
    from one value to a different one; a row whose two columns change in different ways counts
    in both.
    """

    rows: int
    null_filled_rows: int
    value_changed_rows: int


@dataclass(frozen=True)
class ForecastReleaseWrite:
    """How one ingestion run's forecast rows met the rows of the same versions already stored.

    A row counts as overwritten when its version, validity and geocode were stored and a
    prediction input column now holds a different value, empty included; a response older
    than the stored one changes nothing and counts nothing.
    """

    rows: int
    overwritten_rows: int


@dataclass(frozen=True)
class _WindowBound:
    """One side of a forecast validity window and the neighbouring point beyond it."""

    param: str
    column: str
    operator: str
    neighbor_aggregate: str
    neighbor_operator: str


_VALID_START = _WindowBound(
    param="valid_start",
    column="valid_to",
    operator=">=",
    neighbor_aggregate="MAX",
    neighbor_operator="<",
)
_VALID_END = _WindowBound(
    param="valid_end",
    column="valid_from",
    operator="<=",
    neighbor_aggregate="MIN",
    neighbor_operator=">",
)


@dataclass(frozen=True)
class _ForecastRowFilter:
    """Canonical forecast row filters; every vintage they admit is read, none is chosen."""

    geocode: str | None
    dataset_id: str | None
    issued_before: datetime | None
    source_updated_before: datetime | None
    issued_after: datetime | None
    valid_start: datetime | None
    valid_end: datetime | None
    include_adjacent_points: bool
    known_by: datetime | None

    def row_conditions(self) -> tuple[list[str], dict[str, Any]]:
        known = known_by_condition(self.known_by, column="forecast.created_at")
        clauses = [known.sql]
        params: dict[str, Any] = dict(known.params)
        for column, operator, name, value in (
            ("dataset_id", "=", "dataset_id", self.dataset_id),
            ("geocode", "=", "geocode", self.geocode),
            ("issued_at", "<=", "issued_before", self.issued_before),
            ("source_updated_at", "<=", "source_updated_before", self.source_updated_before),
            ("issued_at", ">=", "issued_after", self.issued_after),
        ):
            if value is not None:
                clauses.append(f"{column} {operator} :{name}")
                params[name] = value
        for bound, value in ((_VALID_START, self.valid_start), (_VALID_END, self.valid_end)):
            if value is not None:
                clauses.append(
                    _forecast_window_filter(
                        bound, self.include_adjacent_points, self.known_by is not None
                    )
                )
                params[bound.param] = value
        return clauses, params


def _forecast_window_filter(
    bound: _WindowBound, include_adjacent_points: bool, filters_known_by: bool
) -> str:
    """Keep interpolation endpoints from the same location and forecast vintage.

    Under a knowledge time the endpoint is the nearest point known by then, so a point
    fetched later never hides an earlier known one.
    """
    within_window = f"{bound.column} {bound.operator} :{bound.param}"
    if not include_adjacent_points:
        return within_window
    neighbor_known = " AND neighbor.created_at <= :known_by" if filters_known_by else ""
    return f"""({within_window} OR (
        forecast.valid_from = forecast.valid_to AND forecast.valid_from = (
            SELECT {bound.neighbor_aggregate}(neighbor.valid_from)
            FROM raw_cwa_township_forecast AS neighbor
            WHERE neighbor.dataset_id = forecast.dataset_id
              AND neighbor.geocode = forecast.geocode
              AND neighbor.issued_at = forecast.issued_at
              AND neighbor.source_updated_at = forecast.source_updated_at
              AND neighbor.valid_from = neighbor.valid_to
              AND neighbor.valid_from {bound.neighbor_operator} :{bound.param}{neighbor_known}
        )
    ))"""


def _read_forecast_rows(conn: Connection, filters: _ForecastRowFilter) -> pd.DataFrame:
    clauses, params = filters.row_conditions()
    query = f"""
        SELECT dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode,
               location_name, temperature_c, dew_point_c, apparent_temperature_c,
               relative_humidity_pct, probability_of_precipitation_pct, wind_speed_m_s,
               wind_direction, created_at
        FROM raw_cwa_township_forecast AS forecast
        WHERE {" AND ".join(clauses)}
        ORDER BY valid_from ASC, valid_to ASC, geocode ASC,
                 issued_at DESC, source_updated_at DESC
    """
    return pd.read_sql_query(text(query), conn, params=params)


def _forecast_rows_in_taiwan_time(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame(columns=FORECAST_ROW_COLUMNS)
    for column in FORECAST_TIME_COLUMNS:
        frame[column] = from_storage_time_series(frame[column])
    return frame


class CWAWeatherStore:
    """Canonical CWA station observations and township forecast vintages.

    The reference point weather read takes its station and alias from the ``CWALocation``
    passed in; the store never consults the global CWA ingestion catalog.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def upsert_cwa_observation_batch(self, batch: CWAObservationBatch) -> ObservationBatchWrite:
        """Persist one canonical CWA observation batch and its typed children atomically.

        Rows follow ``batch.fetched_at``, not the order of the writes. An empty temperature or
        humidity never replaces a stored one, so each holds the last fetched reading there was.
        """
        with self._engine.begin() as conn:
            return self.upsert_observation_batch_in(conn, batch)

    @staticmethod
    def upsert_observation_batch_in(
        conn: Connection, batch: CWAObservationBatch
    ) -> ObservationBatchWrite:
        """``upsert_cwa_observation_batch`` inside the caller's transaction."""
        header = {
            "missing_station_ids": serialize_raw_payload(list(batch.missing_station_ids)),
            "raw_payload": serialize_optional_raw_payload(batch.raw_payload),
        }
        observation_records = [
            {
                "observed_at": to_storage_time(observation.observed_at),
                "station_id": observation.station_id,
                "station_name": observation.station_name,
                "town_code": observation.town_code,
                "temperature_c": observation.temperature_c,
                "relative_humidity_pct": observation.relative_humidity_pct,
                "air_pressure_hpa": observation.air_pressure_hpa,
                "precipitation_mm": observation.precipitation_mm,
                "wind_speed_m_s": observation.wind_speed_m_s,
                "wind_direction_deg": observation.wind_direction_deg,
            }
            for observation in batch.observations
        ]
        before = _stored_observation_inputs(conn, observation_records)
        _OBSERVATION_BATCH.upsert(conn, [header], fetched_at=batch.fetched_at)
        _STATION_OBSERVATION.upsert(conn, observation_records, fetched_at=batch.fetched_at)
        after = _stored_observation_inputs(conn, observation_records)
        return _observation_batch_write(len(observation_records), before, after)

    def fetch_cwa_station_observations(
        self,
        start_time: datetime | str | None = None,
        end_time: datetime | str | None = None,
        station_id: str | None = None,
        *,
        known_by: datetime | None,
    ) -> pd.DataFrame:
        """Fetch canonical CWA station observations in Taiwan local time.

        Only rows known by ``known_by`` are read; ``None`` reads every row.
        """
        known = known_by_condition(known_by)
        clauses = [known.sql]
        params: dict[str, Any] = dict(known.params)
        if start_time is not None:
            clauses.append("observed_at >= :start_time")
            params["start_time"] = to_storage_time(pd.Timestamp(start_time))
        if end_time is not None:
            clauses.append("observed_at <= :end_time")
            params["end_time"] = to_storage_time(pd.Timestamp(end_time))
        if station_id is not None:
            clauses.append("station_id = :station_id")
            params["station_id"] = station_id
        query = f"""
            SELECT observed_at, station_id, station_name, town_code,
                   temperature_c, relative_humidity_pct, air_pressure_hpa,
                   precipitation_mm, wind_speed_m_s, wind_direction_deg, created_at
            FROM raw_cwa_station_observation
            WHERE {" AND ".join(clauses)}
            ORDER BY observed_at ASC, station_id ASC
        """
        with self._engine.connect() as conn:
            frame = pd.read_sql_query(text(query), conn, params=params)
        if frame.empty:
            return pd.DataFrame(
                columns=[
                    "observed_at",
                    "station_id",
                    "station_name",
                    "town_code",
                    "temperature_c",
                    "relative_humidity_pct",
                    "air_pressure_hpa",
                    "precipitation_mm",
                    "wind_speed_m_s",
                    "wind_direction_deg",
                    "created_at",
                ]
            )
        frame["observed_at"] = from_storage_time_series(frame["observed_at"])
        return frame

    def upsert_cwa_forecast_releases(
        self, releases: list[CWAForecastRelease]
    ) -> ForecastReleaseWrite:
        """Persist all products from one forecast ingestion run in one transaction.

        The hourly run fetches the current version again until CWA issues the next one, so
        a version holds its last fetched response and ``fetched_at`` is its latest fetch;
        ``created_at`` is the first fetch, of the version and of each of its rows. A township
        missing from a response keeps the rows of the last response that had it.
        """
        with self._engine.begin() as conn:
            writes = [self.upsert_forecast_release_in(conn, release) for release in releases]
        return ForecastReleaseWrite(
            rows=sum(write.rows for write in writes),
            overwritten_rows=sum(write.overwritten_rows for write in writes),
        )

    @staticmethod
    def upsert_forecast_release_in(
        conn: Connection, release: CWAForecastRelease
    ) -> ForecastReleaseWrite:
        """One release of ``upsert_cwa_forecast_releases`` inside the caller's transaction."""
        version = {
            "dataset_id": release.dataset_id,
            "issued_at": to_storage_time(release.issued_at),
            "source_updated_at": to_storage_time(release.source_updated_at),
        }
        header = {
            **version,
            "missing_geocodes": serialize_raw_payload(list(release.missing_geocodes)),
            "raw_payload": serialize_optional_raw_payload(release.raw_payload),
        }
        child_records = [
            {
                **version,
                "valid_from": to_storage_time(point.valid_from),
                "valid_to": to_storage_time(point.valid_to),
                "geocode": point.geocode,
                "location_name": point.location_name,
                "temperature_c": point.temperature_c,
                "dew_point_c": point.dew_point_c,
                "apparent_temperature_c": point.apparent_temperature_c,
                "relative_humidity_pct": point.relative_humidity_pct,
                "probability_of_precipitation_pct": point.probability_of_precipitation_pct,
                "wind_speed_m_s": point.wind_speed_m_s,
                "wind_direction": point.wind_direction,
            }
            for point in release.forecasts
        ]
        before = _stored_forecast_inputs(conn, version)
        _FORECAST_RELEASE.upsert(conn, [header], fetched_at=release.fetched_at)
        _TOWNSHIP_FORECAST.upsert(conn, child_records, fetched_at=release.fetched_at)
        after = _stored_forecast_inputs(conn, version)
        overwritten = sum(after[key] != inputs for key, inputs in before.items())
        return ForecastReleaseWrite(rows=len(child_records), overwritten_rows=overwritten)

    def fetch_cwa_forecast_rows(
        self,
        *,
        geocode: str | None = None,
        dataset_id: str | None = None,
        issued_before: datetime | str | None = None,
        source_updated_before: datetime | str | None = None,
        issued_after: datetime | str | None = None,
        valid_start: datetime | str | None = None,
        valid_end: datetime | str | None = None,
        include_adjacent_points: bool = False,
        known_by: datetime | None,
    ) -> pd.DataFrame:
        """Fetch canonical forecast rows of every vintage the filters admit.

        The store chooses no version: which vintage supplies a value is the weather
        resolution's rule. ``issued_after`` leaves out vintages issued before it; serving
        passes the staleness limit, since an older vintage would be discarded as stale
        anyway, so a point-in-time read never scans the geocode's whole history.
        ``include_adjacent_points`` adds, per vintage, the nearest point beyond each
        window bound as an interpolation endpoint.

        Only rows known by ``known_by`` are read, so a version or township row
        fetched later is unknown; ``None`` reads every row. Cutoffs and window bounds
        are Taiwan-local instants or their text; an omitted bound binds no condition.
        """
        filters = _ForecastRowFilter(
            geocode=geocode,
            dataset_id=dataset_id,
            issued_before=_optional_bound(issued_before),
            source_updated_before=_optional_bound(source_updated_before),
            issued_after=_optional_bound(issued_after),
            valid_start=_optional_bound(valid_start),
            valid_end=_optional_bound(valid_end),
            include_adjacent_points=include_adjacent_points,
            known_by=known_by,
        )
        with self._engine.connect() as conn:
            frame = _read_forecast_rows(conn, filters)
        return _forecast_rows_in_taiwan_time(frame)

    def first_forecast_known_at(self) -> datetime | None:
        """The knowledge time of the first stored forecast version; ``None`` before any.

        Before it no point in time knows a forecast, so a standard backtest starts there.
        """
        with self._engine.connect() as conn:
            first = conn.execute(text("SELECT MIN(created_at) FROM raw_cwa_forecast_release"))
            value = first.scalar_one_or_none()
        return None if value is None else from_storage_time(value, column="created_at")

    def fetch_weather_range(
        self,
        *,
        reference_point: CWALocation,
        start_time: datetime | str | None = None,
        end_time: datetime | str | None = None,
        known_by: datetime | None,
    ) -> pd.DataFrame:
        """Fetch historical CWA station observations of one weather reference point.

        Parameters
        ----------
        reference_point : CWALocation
            The weather reference point whose station is read; the result's
            ``location`` column carries its alias.
        start_time : datetime | str | None
            Start of time filter range (inclusive).
        end_time : datetime | str | None
            End of time filter range (inclusive).
        known_by : datetime | None
            Read only observations known by then; ``None`` reads every observation.

        Returns
        -------
        pd.DataFrame
            Sorted DataFrame of weather observation records.
        """
        canonical = self.fetch_cwa_station_observations(
            start_time=start_time,
            end_time=end_time,
            station_id=reference_point.station_id,
            known_by=known_by,
        )
        result = canonical.rename(
            columns={
                "observed_at": "time",
                "temperature_c": TEMPERATURE_COL,
                "relative_humidity_pct": RELATIVE_HUMIDITY_COL,
            }
        )
        result[LOCATION_COL] = reference_point.alias
        if result.empty:
            result["time"] = pd.to_datetime(result["time"])
        return result[
            [
                "time",
                "station_id",
                LOCATION_COL,
                TEMPERATURE_COL,
                RELATIVE_HUMIDITY_COL,
                "created_at",
            ]
        ]


_InputValues = tuple[float | None, ...]


def _stored_observation_inputs(
    conn: Connection, records: list[dict[str, Any]]
) -> dict[tuple[datetime, str], _InputValues]:
    """Prediction input values already stored under the batch's keys, by key."""
    if not records:
        return {}
    query = text(
        f"""
        SELECT observed_at, station_id, {", ".join(PREDICTION_INPUT_COLUMNS)}
        FROM raw_cwa_station_observation
        WHERE observed_at IN :observed_at AND station_id IN :station_id
        """
    ).bindparams(bindparam("observed_at", expanding=True), bindparam("station_id", expanding=True))
    rows = conn.execute(
        query,
        {
            "observed_at": list({record["observed_at"] for record in records}),
            "station_id": list({record["station_id"] for record in records}),
        },
    ).mappings()
    return {_observation_key(row): _prediction_inputs(row) for row in rows}


def _observation_batch_write(
    rows: int,
    before: dict[tuple[datetime, str], _InputValues],
    after: dict[tuple[datetime, str], _InputValues],
) -> ObservationBatchWrite:
    """Count the stored rows whose prediction inputs the write filled or changed."""
    changes = [
        [(old, new) for old, new in zip(inputs, after[key], strict=True) if old != new]
        for key, inputs in before.items()
    ]
    return ObservationBatchWrite(
        rows=rows,
        null_filled_rows=sum(any(old is None for old, _ in row) for row in changes),
        value_changed_rows=sum(any(old is not None for old, _ in row) for row in changes),
    )


def _stored_forecast_inputs(
    conn: Connection, version: Mapping[str, Any]
) -> dict[tuple[datetime, datetime, str], _InputValues]:
    """Prediction input values already stored for one forecast version, by point key."""
    rows = conn.execute(
        text(
            f"""
            SELECT valid_from, valid_to, geocode, {", ".join(PREDICTION_INPUT_COLUMNS)}
            FROM raw_cwa_township_forecast
            WHERE dataset_id = :dataset_id AND issued_at = :issued_at
              AND source_updated_at = :source_updated_at
            """
        ),
        {key: version[key] for key in ("dataset_id", "issued_at", "source_updated_at")},
    ).mappings()
    return {_forecast_point_key(row): _prediction_inputs(row) for row in rows}


def _observation_key(row: Mapping[Any, Any]) -> tuple[datetime, str]:
    """A station row's key; stored and bound instants compare as the same Taiwan-local time."""
    return from_storage_time(row["observed_at"], column="observed_at"), row["station_id"]


def _forecast_point_key(row: Mapping[Any, Any]) -> tuple[datetime, datetime, str]:
    """A forecast row's key within its version."""
    return (
        from_storage_time(row["valid_from"], column="valid_from"),
        from_storage_time(row["valid_to"], column="valid_to"),
        row["geocode"],
    )


def _prediction_inputs(row: Mapping[Any, Any]) -> _InputValues:
    return tuple(
        None if pd.isna(row[column]) else row[column] for column in PREDICTION_INPUT_COLUMNS
    )


def _optional_bound(value: datetime | str | None) -> datetime | None:
    """A Taiwan-local cutoff or window bound, or its text, as a storage time.

    An omitted bound, and text that parses to ``NaT``, give ``None``, which binds no condition.
    """
    return None if value is None else to_storage_time_or_none(pd.Timestamp(value))
