"""What differs between the sources of one import: parsing, storing and what counts as a warning.

Every source goes through the same import (``shiro_mlops.raw_import.importer``). Its declaration
turns an object's bytes into rows, writes them through the store's conditional upsert, names the
tables they go into, and names what a partly complete response lacked. The slot and fetch time
come from the object's metadata.
Whole responses are not stored again: ``raw_payload`` is left empty except on regional rows,
which hold only their own source fields.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Generic, TypeAlias, TypeVar

from sqlalchemy.engine import Connection

from shiro_mlops.core.storage_time import from_storage_time, from_storage_time_or_none
from shiro_mlops.data.cwa_client import (
    CWAForecastRelease,
    CWALocation,
    CWAObservationBatch,
    forecast_file_payload,
    parse_forecast_release,
    parse_observation_batch,
)
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.taipower_regional_supply_demand import (
    RegionalSupplyDemandRows,
    parse_regional_supply_demand_rows,
)
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.data.taipower_supply_demand import (
    TaipowerSupplyDemandSnapshot,
    parse_supply_demand_payload,
)
from shiro_mlops.data.taipower_supply_demand_repository import TaipowerSupplyDemandRepository
from shiro_mlops.data.taipower_unit_generation import (
    TaipowerUnitGenerationBatch,
    parse_unit_generation_payload,
)
from shiro_mlops.data.taipower_unit_generation_repository import TaipowerUnitGenerationRepository
from shiro_mlops.raw_responses.objects import ObjectMetadata

Locations: TypeAlias = dict[str, CWALocation]
Rows = TypeVar("Rows")


@dataclass(frozen=True)
class ResponseTimes:
    """An object's fetch time and slot from its metadata, in Taiwan-local time."""

    fetched_at: datetime
    slot: datetime | None

    @classmethod
    def of(cls, metadata: ObjectMetadata) -> "ResponseTimes":
        return cls(
            from_storage_time(metadata.fetched_at, column="fetched-at"),
            from_storage_time_or_none(metadata.slot),
        )

    @property
    def required_slot(self) -> datetime:
        if self.slot is None:
            raise ValueError("a Taipower object's metadata must state its slot")
        return self.slot


@dataclass(frozen=True)
class SourceImport(Generic[Rows]):
    """One source's part of the import.

    ``parse`` raises when the response gives no row at all. ``write`` stores what it returned,
    inside the caller's transaction, as fetched at the given time, into ``tables`` and no other.
    ``dataset_id`` tells its rows apart where sources share their tables.
    """

    parse: Callable[[bytes, ResponseTimes, Locations], Rows]
    write: Callable[[Connection, Rows, datetime], object]
    warnings: Callable[[Rows], tuple[str, ...]]
    tables: tuple[str, ...]
    dataset_id: str | None = None


def _parse_supply_demand(
    raw: bytes, times: ResponseTimes, _: Locations
) -> TaipowerSupplyDemandSnapshot:
    snapshot = parse_supply_demand_payload(json.loads(raw), observed_at=times.required_slot)
    return replace(snapshot, raw_payload=None)


def _write_supply_demand(
    conn: Connection, snapshot: TaipowerSupplyDemandSnapshot, fetched_at: datetime
) -> None:
    TaipowerSupplyDemandRepository.upsert_in(conn, snapshot, fetched_at=fetched_at)


def _parse_regions(raw: bytes, times: ResponseTimes, _: Locations) -> RegionalSupplyDemandRows:
    return parse_regional_supply_demand_rows(
        raw.decode("utf-8-sig"), observed_at=times.required_slot
    )


def _write_regions(conn: Connection, rows: RegionalSupplyDemandRows, fetched_at: datetime) -> None:
    TaipowerRegionalSupplyDemandRepository.upsert_in(conn, rows.snapshots, fetched_at=fetched_at)


def _parse_units(raw: bytes, times: ResponseTimes, _: Locations) -> TaipowerUnitGenerationBatch:
    batch = parse_unit_generation_payload(json.loads(raw), observed_at=times.required_slot)
    return replace(batch, raw_payload=None)


def _write_units(
    conn: Connection, batch: TaipowerUnitGenerationBatch, fetched_at: datetime
) -> None:
    TaipowerUnitGenerationRepository.upsert_in(conn, batch, fetched_at=fetched_at)


def _parse_observations(
    raw: bytes, times: ResponseTimes, locations: Locations
) -> CWAObservationBatch:
    batch = parse_observation_batch(
        json.loads(raw), fetched_at=times.fetched_at, locations=locations
    )
    if not batch.observations:
        raise ValueError("no observation of any configured station")
    return replace(batch, raw_payload=None)


def _parse_forecasts_of(
    dataset_id: str,
) -> Callable[[bytes, ResponseTimes, Locations], CWAForecastRelease]:
    def parse(raw: bytes, times: ResponseTimes, locations: Locations) -> CWAForecastRelease:
        release = parse_forecast_release(
            forecast_file_payload(raw),
            dataset_id=dataset_id,
            fetched_at=times.fetched_at,
            locations=locations,
        )
        if not release.forecasts:
            raise ValueError("no forecast of any configured township")
        return replace(release, raw_payload=None)

    return parse


def _forecast_import(dataset_id: str) -> SourceImport[CWAForecastRelease]:
    return SourceImport(
        parse=_parse_forecasts_of(dataset_id),
        write=lambda conn, release, _: CWAWeatherStore.upsert_forecast_release_in(conn, release),
        warnings=lambda release: tuple(
            f"missing township {geocode}" for geocode in release.missing_geocodes
        ),
        tables=("raw_cwa_forecast_release", "raw_cwa_township_forecast"),
        dataset_id=dataset_id,
    )


def _skipped(rows: RegionalSupplyDemandRows | TaipowerUnitGenerationBatch) -> tuple[str, ...]:
    return tuple(f"skipped {reason}" for reason in rows.skipped_rows)


SOURCE_IMPORTS: dict[str, SourceImport[Any]] = {
    "taipower_supply_demand": SourceImport(
        parse=_parse_supply_demand,
        write=_write_supply_demand,
        warnings=lambda _: (),
        tables=("raw_taipower_supply_demand_snapshot",),
    ),
    "taipower_regional_supply_demand": SourceImport(
        parse=_parse_regions,
        write=_write_regions,
        warnings=_skipped,
        tables=("raw_taipower_regional_supply_demand_snapshot",),
    ),
    "taipower_unit_generation": SourceImport(
        parse=_parse_units,
        write=_write_units,
        warnings=_skipped,
        tables=("raw_taipower_unit_generation_batch", "raw_taipower_unit_generation_snapshot"),
    ),
    "cwa_observation": SourceImport(
        parse=_parse_observations,
        write=lambda conn, batch, _: CWAWeatherStore.upsert_observation_batch_in(conn, batch),
        warnings=lambda batch: tuple(
            f"missing station {station_id}" for station_id in batch.missing_station_ids
        ),
        tables=("raw_cwa_observation_batch", "raw_cwa_station_observation"),
    ),
    "cwa_forecast_f_d0047_089": _forecast_import("F-D0047-089"),
    "cwa_forecast_f_d0047_091": _forecast_import("F-D0047-091"),
}
"""One declaration per source of ``shiro_mlops.raw_responses``'s source list."""
