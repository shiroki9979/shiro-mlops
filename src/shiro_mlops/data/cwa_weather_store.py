"""The CWA weather store: canonical station observations and township forecast vintages.

One observation batch, its header and station rows, is written in one transaction, and
so is every product of one forecast ingestion run. Callers pass and receive
observation, issue and validity instants in Taiwan-local time.
A row's ``created_at`` is the store clock at its first write and is its knowledge time
(知悉時間, ADR-0018): the prediction input reads take a required ``known_by`` and keep
only rows written by then, while ``None`` reads every row, as training does.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pandas as pd
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.constants import LOCATION_COL, RELATIVE_HUMIDITY_COL, TEMPERATURE_COL
from shiro_mlops.core.datetime_utils import taiwan_now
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
from shiro_mlops.data.repository_utils import serialize_raw_payload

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


@dataclass(frozen=True)
class ObservationBatchWrite:
    """How one observation batch's station rows met the rows already stored.

    A row counts as overwritten when its key was stored and a prediction input column
    changes. An empty value never replaces a stored one, so an observation column changes
    either from empty to a value or from one value to a different one; a row whose two
    columns change in different ways counts in both.
    """

    rows: int
    null_filled_rows: int
    value_changed_rows: int


@dataclass(frozen=True)
class ForecastReleaseWrite:
    """How one ingestion run's forecast rows met the rows of the same versions already stored.

    A row counts as overwritten when its version, validity and geocode were stored and a
    prediction input column now holds a different value, empty included.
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
    written later never hides an earlier known one.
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

    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] = taiwan_now) -> None:
        """``clock`` gives the Taiwan-local instant a write stamps on the rows it creates."""
        self._engine = engine
        self._clock = clock

    def upsert_cwa_observation_batch(self, batch: CWAObservationBatch) -> ObservationBatchWrite:
        """Persist one canonical CWA observation batch and its typed children atomically.

        Overwrites are counted against the rows stored before the batch, in the same
        transaction; ``created_at`` keeps each row's first write.
        """
        created_at = to_storage_time(self._clock())
        header = {
            "fetched_at": to_storage_time(batch.fetched_at),
            "missing_station_ids": serialize_raw_payload(list(batch.missing_station_ids)),
            "raw_payload": serialize_raw_payload(batch.raw_payload),
            "created_at": created_at,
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
                "created_at": created_at,
            }
            for observation in batch.observations
        ]
        header_stmt = text(
            """
            INSERT INTO raw_cwa_observation_batch
                (fetched_at, missing_station_ids, raw_payload, created_at)
            VALUES (:fetched_at, :missing_station_ids, :raw_payload, :created_at)
            ON CONFLICT (fetched_at) DO UPDATE SET
                missing_station_ids = EXCLUDED.missing_station_ids,
                raw_payload = EXCLUDED.raw_payload
            """
        )
        child_stmt = text(
            """
            INSERT INTO raw_cwa_station_observation (
                observed_at, station_id, station_name, town_code,
                temperature_c, relative_humidity_pct, air_pressure_hpa,
                precipitation_mm, wind_speed_m_s, wind_direction_deg, created_at
            ) VALUES (
                :observed_at, :station_id, :station_name, :town_code,
                :temperature_c, :relative_humidity_pct, :air_pressure_hpa,
                :precipitation_mm, :wind_speed_m_s, :wind_direction_deg, :created_at
            )
            ON CONFLICT (observed_at, station_id) DO UPDATE SET
                station_name = EXCLUDED.station_name,
                town_code = EXCLUDED.town_code,
                temperature_c = COALESCE(EXCLUDED.temperature_c, raw_cwa_station_observation.temperature_c),
                relative_humidity_pct = COALESCE(EXCLUDED.relative_humidity_pct, raw_cwa_station_observation.relative_humidity_pct),
                air_pressure_hpa = EXCLUDED.air_pressure_hpa,
                precipitation_mm = EXCLUDED.precipitation_mm,
                wind_speed_m_s = EXCLUDED.wind_speed_m_s,
                wind_direction_deg = EXCLUDED.wind_direction_deg
            """
        )
        with self._engine.begin() as conn:
            stored = _stored_observation_inputs(conn, observation_records)
            conn.execute(header_stmt, header)
            if observation_records:
                conn.execute(child_stmt, observation_records)
        return _observation_batch_write(observation_records, stored)

    def fetch_cwa_station_observations(
        self,
        start_time: datetime | str | None = None,
        end_time: datetime | str | None = None,
        station_id: str | None = None,
        *,
        known_by: datetime | None,
    ) -> pd.DataFrame:
        """Fetch canonical CWA station observations in Taiwan local time.

        Only rows written by ``known_by`` are read; ``None`` reads every row.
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

        The hourly run fetches the current version again until CWA issues the next one.
        A version already stored takes this run's ``fetched_at``, ``missing_geocodes`` and
        ``raw_payload``, so ``fetched_at`` is the latest fetch of the version; ``created_at``
        keeps its first write, on the version and on each of its rows. Overwritten rows are
        counted against the rows stored before this run, in the same transaction.
        """
        created_at = to_storage_time(self._clock())
        with self._engine.begin() as conn:
            writes = [
                self._upsert_cwa_forecast_release(conn, release, created_at) for release in releases
            ]
        return ForecastReleaseWrite(
            rows=sum(write.rows for write in writes),
            overwritten_rows=sum(write.overwritten_rows for write in writes),
        )

    def _upsert_cwa_forecast_release(
        self, conn: Connection, release: CWAForecastRelease, created_at: datetime
    ) -> ForecastReleaseWrite:
        header = {
            "dataset_id": release.dataset_id,
            "issued_at": to_storage_time(release.issued_at),
            "source_updated_at": to_storage_time(release.source_updated_at),
            "fetched_at": to_storage_time(release.fetched_at),
            "missing_geocodes": serialize_raw_payload(list(release.missing_geocodes)),
            "raw_payload": serialize_raw_payload(release.raw_payload),
            "created_at": created_at,
        }
        child_records = [
            {
                "dataset_id": release.dataset_id,
                "issued_at": to_storage_time(release.issued_at),
                "source_updated_at": to_storage_time(release.source_updated_at),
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
                "created_at": created_at,
            }
            for point in release.forecasts
        ]
        header_stmt = text(
            """
            INSERT INTO raw_cwa_forecast_release (
                dataset_id, issued_at, source_updated_at, fetched_at,
                missing_geocodes, raw_payload, created_at
            ) VALUES (
                :dataset_id, :issued_at, :source_updated_at, :fetched_at,
                :missing_geocodes, :raw_payload, :created_at
            )
            ON CONFLICT (dataset_id, issued_at, source_updated_at) DO UPDATE SET
                fetched_at = EXCLUDED.fetched_at,
                missing_geocodes = EXCLUDED.missing_geocodes,
                raw_payload = EXCLUDED.raw_payload
            """
        )
        child_stmt = text(
            """
            INSERT INTO raw_cwa_township_forecast (
                dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode,
                location_name, temperature_c, dew_point_c, apparent_temperature_c,
                relative_humidity_pct, probability_of_precipitation_pct, wind_speed_m_s,
                wind_direction, created_at
            ) VALUES (
                :dataset_id, :issued_at, :source_updated_at, :valid_from, :valid_to, :geocode,
                :location_name, :temperature_c, :dew_point_c, :apparent_temperature_c,
                :relative_humidity_pct, :probability_of_precipitation_pct, :wind_speed_m_s,
                :wind_direction, :created_at
            )
            ON CONFLICT (
                dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode
            ) DO UPDATE SET
                location_name = EXCLUDED.location_name,
                temperature_c = EXCLUDED.temperature_c,
                dew_point_c = EXCLUDED.dew_point_c,
                apparent_temperature_c = EXCLUDED.apparent_temperature_c,
                relative_humidity_pct = EXCLUDED.relative_humidity_pct,
                probability_of_precipitation_pct = EXCLUDED.probability_of_precipitation_pct,
                wind_speed_m_s = EXCLUDED.wind_speed_m_s,
                wind_direction = EXCLUDED.wind_direction
            """
        )
        stored = _stored_forecast_inputs(conn, header)
        conn.execute(header_stmt, header)
        if child_records:
            conn.execute(child_stmt, child_records)
        overwritten = sum(
            _forecast_point_key(record) in stored
            and stored[_forecast_point_key(record)] != _prediction_inputs(record)
            for record in child_records
        )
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

        Only rows written by ``known_by`` are read, so a version or township row
        stored later is unknown; ``None`` reads every row. Cutoffs and window bounds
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
            Read only observations written by then; ``None`` reads every observation.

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
    records: list[dict[str, Any]], stored: dict[tuple[datetime, str], _InputValues]
) -> ObservationBatchWrite:
    """Count overwrites as the observation upsert applies them: an empty value keeps the stored one."""
    null_filled = value_changed = 0
    for record in records:
        before = stored.get(_observation_key(record))
        if before is None:
            continue
        written = [
            (old, new) for old, new in zip(before, _prediction_inputs(record)) if new is not None
        ]
        null_filled += any(old is None for old, _ in written)
        value_changed += any(old is not None and old != new for old, new in written)
    return ObservationBatchWrite(
        rows=len(records), null_filled_rows=null_filled, value_changed_rows=value_changed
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
