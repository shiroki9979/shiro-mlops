"""The one rule from stored rows to objects: the audit, the preview and the upload all read this.

``rebuild_objects`` yields, source by source, an object for every stored response and a problem
for everything that keeps the rows from being imported again as they are.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from functools import partial
from itertools import groupby
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine, RowMapping

from shiro_mlops import __version__
from shiro_mlops.core.storage_time import (
    StoredInstant,
    from_storage_time,
    from_storage_time_or_none,
    to_storage_time,
    to_storage_time_or_none,
)
from shiro_mlops.raw_backfill.content import (
    UnusablePayloadError,
    csv_content,
    json_content,
    xml_content,
)
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_responses.formats import matches_format
from shiro_mlops.raw_responses.objects import (
    FormatCheck,
    Origin,
    Provenance,
    RawResponseObject,
    build_object,
)
from shiro_mlops.raw_responses.sources import Source, load_sources

_PROVENANCE = Provenance(Origin.BACKFILL, __version__)
# WHY-NOT(_ROWS_IN_MEMORY): one forecast response is megabytes of XML, so the whole history, or a
# driver's usual batch of it, does not fit in memory.
_ROWS_IN_MEMORY = 10


class AuditItem(StrEnum):
    """What can be wrong with the stored rows; anything of any item stops an upload."""

    KEY_COLLISION = "key_collision"
    UNUSABLE_PAYLOAD = "unusable_payload"
    UNUSABLE_TIME = "unusable_time"
    REGIONAL_SLOT_MIXED_CREATED_AT = "regional_slot_mixed_created_at"
    REGIONAL_SLOT_MIXED_SOURCE_TIME = "regional_slot_mixed_source_time"
    UNIT_ROW_FROM_EARLIER_RESPONSE = "unit_row_from_earlier_response"
    UNIT_SLOT_WITHOUT_HEADER = "unit_slot_without_header"
    OBSERVATION_WITHOUT_BATCH = "observation_without_batch"
    FORECAST_ROW_WITHOUT_RELEASE = "forecast_row_without_release"
    FORECAST_ROW_ADDED_LATER = "forecast_row_added_later"


@dataclass(frozen=True)
class Problem:
    """One row, slot or version with something wrong; ``row`` names its key in Taiwan time."""

    item: AuditItem
    source_id: str
    row: str
    detail: str = ""


@dataclass(frozen=True)
class RebuiltObject:
    """One object ready to write, and the row it came from.

    ``still_refetched`` marks the forecast version its dataset fetched last, which the host's
    hourly run may fetch again.
    """

    obj: RawResponseObject
    row: str
    still_refetched: bool = False


@contextmanager
def reading(engine: Engine) -> Iterator[Connection]:
    """A connection that only reads, and sees the rows as they are now until it is closed."""
    with engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN")
        else:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        yield conn


def rebuild_objects(conn: Connection) -> Iterator[RebuiltObject | Problem]:
    """Every object of every source, in source list order, and every problem but a key collision.

    Rows are read a few at a time. Call it on a connection from ``reading``, so that reading twice
    gives the same.
    """
    for source in load_sources().values():
        yield from _SOURCE_ROWS[source.id](conn, source)


@dataclass(frozen=True)
class _StoredResponse:
    """What one object is made from."""

    source: Source
    row: str
    created_at: datetime | None
    content: Callable[[], bytes]
    slot: datetime | None = None
    original_fetched_at: datetime | None = None
    still_refetched: bool = False

    def rebuilt(self) -> RebuiltObject | Problem:
        if self.created_at is None:
            return self._problem(AuditItem.UNUSABLE_TIME, "no created_at gives its fetch time")
        if self.slot is not None and self.slot.microsecond:
            return self._problem(AuditItem.UNUSABLE_TIME, "observed_at is not on a whole second")
        try:
            raw = self.content()
        except UnusablePayloadError as error:
            return self._problem(AuditItem.UNUSABLE_PAYLOAD, str(error))
        if not matches_format(self.source.format, raw):
            detail = f"the content is not {self.source.format.value}"
            return self._problem(AuditItem.UNUSABLE_PAYLOAD, detail)
        built = build_object(self.source, self.created_at, raw, FormatCheck.MATCH, _PROVENANCE)
        metadata = replace(
            built.metadata, slot=self.slot, original_fetched_at=self.original_fetched_at
        )
        return RebuiltObject(replace(built, metadata=metadata), self.row, self.still_refetched)

    def _problem(self, item: AuditItem, detail: str) -> Problem:
        return Problem(item, self.source.id, self.row, detail)


def _supply_demand(conn: Connection, source: Source) -> Iterator[RebuiltObject | Problem]:
    for row in _rows(
        conn,
        "SELECT observed_at, created_at, CAST(raw_payload AS TEXT) AS payload "
        "FROM raw_taipower_supply_demand_snapshot ORDER BY observed_at",
    ):
        observed_at = _instant(row, "observed_at")
        yield _StoredResponse(
            source=source,
            row=_at("observed_at", observed_at),
            created_at=_instant_or_none(row["created_at"]),
            content=partial(json_content, row["payload"]),
            slot=observed_at,
        ).rebuilt()


def _regional_supply_demand(conn: Connection, source: Source) -> Iterator[RebuiltObject | Problem]:
    rows = _rows(
        conn,
        "SELECT observed_at, region, created_at, source_time, CAST(raw_payload AS TEXT) AS payload "
        "FROM raw_taipower_regional_supply_demand_snapshot ORDER BY observed_at, region",
    )
    for observed_at, in_slot in groupby(rows, key=lambda row: _instant(row, "observed_at")):
        regions = list(in_slot)
        stored_by_region = {row["region"]: row["payload"] for row in regions}
        slot = _at("observed_at", observed_at)
        created = {_instant_or_none(row["created_at"]) for row in regions}
        known = {instant for instant in created if instant is not None}
        if len(known) > 1:
            yield Problem(AuditItem.REGIONAL_SLOT_MIXED_CREATED_AT, source.id, slot)
        if len({_instant(row, "source_time") for row in regions}) > 1:
            yield Problem(AuditItem.REGIONAL_SLOT_MIXED_SOURCE_TIME, source.id, slot)
        yield _StoredResponse(
            source=source,
            row=slot,
            created_at=None if None in created else min(known),
            content=partial(csv_content, stored_by_region),
            slot=observed_at,
        ).rebuilt()


def _unit_generation(conn: Connection, source: Source) -> Iterator[RebuiltObject | Problem]:
    slots = _unit_slots(conn)
    for row in _rows(
        conn,
        "SELECT observed_at, CAST(raw_payload AS TEXT) AS payload "
        "FROM raw_taipower_unit_generation_batch ORDER BY observed_at",
    ):
        observed_at = _instant(row, "observed_at")
        slot = slots.pop(observed_at, None)
        if slot is not None and slot.first_source_time < slot.last_source_time:
            yield from _units_of_earlier_responses(conn, source, observed_at, slot)
        yield _StoredResponse(
            source=source,
            row=_at("observed_at", observed_at),
            created_at=None if slot is None else slot.first_created_at,
            content=partial(json_content, row["payload"]),
            slot=observed_at,
        ).rebuilt()
    for observed_at in slots:
        row_key = _at("observed_at", observed_at)
        yield Problem(AuditItem.UNIT_SLOT_WITHOUT_HEADER, source.id, row_key)


@dataclass(frozen=True)
class _UnitSlot:
    """The unit rows of one slot; no first ``created_at`` when any of them lacks one."""

    first_created_at: datetime | None
    first_source_time: datetime
    last_source_time: datetime


def _unit_slots(conn: Connection) -> dict[datetime, _UnitSlot]:
    """Read in one pass: the table holds a few hundred rows a slot."""
    return {
        _instant(row, "observed_at"): _UnitSlot(
            _instant_or_none(row["created_at"]),
            _instant(row, "first_source_time"),
            _instant(row, "last_source_time"),
        )
        for row in _rows(
            conn,
            "SELECT observed_at, MIN(source_time) AS first_source_time, "
            "MAX(source_time) AS last_source_time, "
            "CASE WHEN COUNT(created_at) = COUNT(*) THEN MIN(created_at) END AS created_at "
            "FROM raw_taipower_unit_generation_snapshot GROUP BY observed_at ORDER BY observed_at",
        )
    }


def _units_of_earlier_responses(
    conn: Connection, source: Source, observed_at: datetime, slot: _UnitSlot
) -> Iterator[Problem]:
    """The header holds the slot's last response, which these rows are not in."""
    for row in _rows(
        conn,
        "SELECT unit_type, unit_name FROM raw_taipower_unit_generation_snapshot "
        "WHERE observed_at = :observed_at AND source_time < :last_source_time "
        "ORDER BY unit_type, unit_name",
        observed_at=observed_at,
        last_source_time=slot.last_source_time,
    ):
        yield Problem(
            AuditItem.UNIT_ROW_FROM_EARLIER_RESPONSE,
            source.id,
            f"{_at('observed_at', observed_at)} unit_type={row['unit_type']} "
            f"unit_name={row['unit_name']}",
        )


def _observations(conn: Connection, source: Source) -> Iterator[RebuiltObject | Problem]:
    for row in _rows(
        conn,
        "SELECT fetched_at, created_at, CAST(raw_payload AS TEXT) AS payload "
        "FROM raw_cwa_observation_batch ORDER BY fetched_at",
    ):
        fetched_at = _instant(row, "fetched_at")
        yield _StoredResponse(
            source=source,
            row=_at("fetched_at", fetched_at),
            created_at=_instant_or_none(row["created_at"]),
            content=partial(json_content, row["payload"]),
            original_fetched_at=fetched_at,
        ).rebuilt()
    for row in _rows(
        conn,
        "SELECT observed_at, station_id FROM raw_cwa_station_observation AS station "
        "WHERE NOT EXISTS (SELECT 1 FROM raw_cwa_observation_batch AS batch "
        "WHERE batch.created_at = station.created_at) ORDER BY observed_at, station_id",
    ):
        yield Problem(
            AuditItem.OBSERVATION_WITHOUT_BATCH,
            source.id,
            f"{_at('observed_at', _instant(row, 'observed_at'))} station_id={row['station_id']}",
        )


def _forecasts(conn: Connection, source: Source) -> Iterator[RebuiltObject | Problem]:
    dataset_id = SOURCE_IMPORTS[source.id].dataset_id
    last_fetched_at = conn.execute(
        text("SELECT MAX(fetched_at) FROM raw_cwa_forecast_release WHERE dataset_id = :dataset_id"),
        {"dataset_id": dataset_id},
    ).scalar_one()
    for row in _rows(
        conn,
        "SELECT dataset_id, issued_at, source_updated_at, fetched_at, created_at, "
        "CAST(raw_payload AS TEXT) AS payload FROM raw_cwa_forecast_release "
        "WHERE dataset_id = :dataset_id ORDER BY issued_at, source_updated_at",
        dataset_id=dataset_id,
    ):
        yield _StoredResponse(
            source=source,
            row=_version(row),
            created_at=_instant_or_none(row["created_at"]),
            content=partial(xml_content, row["payload"]),
            original_fetched_at=_instant(row, "fetched_at"),
            still_refetched=row["fetched_at"] == last_fetched_at,
        ).rebuilt()
    yield from _misplaced_township_rows(conn, source, dataset_id)


def _misplaced_township_rows(
    conn: Connection, source: Source, dataset_id: str | None
) -> Iterator[Problem]:
    for row in _rows(
        conn,
        "SELECT township.dataset_id, township.issued_at, township.source_updated_at, "
        "township.valid_from, township.valid_to, township.geocode, "
        "release.dataset_id AS release_dataset_id "
        "FROM raw_cwa_township_forecast AS township LEFT JOIN raw_cwa_forecast_release AS release "
        "ON release.dataset_id = township.dataset_id AND release.issued_at = township.issued_at "
        "AND release.source_updated_at = township.source_updated_at "
        "WHERE township.dataset_id = :dataset_id AND (release.dataset_id IS NULL "
        "OR township.created_at IS NULL OR township.created_at > release.created_at) "
        "ORDER BY township.issued_at, township.source_updated_at, township.valid_from, "
        "township.valid_to, township.geocode",
        dataset_id=dataset_id,
    ):
        yield Problem(
            AuditItem.FORECAST_ROW_WITHOUT_RELEASE
            if row["release_dataset_id"] is None
            else AuditItem.FORECAST_ROW_ADDED_LATER,
            source.id,
            f"{_version(row)} {_at('valid_from', _instant(row, 'valid_from'))} "
            f"{_at('valid_to', _instant(row, 'valid_to'))} geocode={row['geocode']}",
        )


_SOURCE_ROWS: dict[str, Callable[[Connection, Source], Iterator[RebuiltObject | Problem]]] = {
    "taipower_supply_demand": _supply_demand,
    "taipower_regional_supply_demand": _regional_supply_demand,
    "taipower_unit_generation": _unit_generation,
    "cwa_observation": _observations,
    "cwa_forecast_f_d0047_089": _forecasts,
    "cwa_forecast_f_d0047_091": _forecasts,
}


def _rows(conn: Connection, sql: str, **params: Any) -> Iterator[RowMapping]:
    options = {"yield_per": _ROWS_IN_MEMORY}
    yield from conn.execute(text(sql), params, execution_options=options).mappings()


def _instant(row: RowMapping, column: str) -> datetime:
    return to_storage_time(from_storage_time(row[column], column=column))


def _instant_or_none(stored: StoredInstant) -> datetime | None:
    return to_storage_time_or_none(from_storage_time_or_none(stored))


def _at(name: str, instant: datetime) -> str:
    return f"{name}={from_storage_time(instant, column=name).isoformat()}+08:00"


def _version(row: RowMapping) -> str:
    updated_at = _at("source_updated_at", _instant(row, "source_updated_at"))
    return f"{row['dataset_id']} {_at('issued_at', _instant(row, 'issued_at'))} {updated_at}"
