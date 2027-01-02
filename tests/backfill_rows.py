"""Rows as the host's own ingestion stores them, for the backfill that turns them into objects."""

import gzip
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.data.cwa_client import (
    forecast_file_payload,
    parse_forecast_release,
    parse_observation_batch,
)
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.taipower_regional_supply_demand import parse_regional_supply_demand_csv
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.data.taipower_supply_demand import parse_supply_demand_payload
from shiro_mlops.data.taipower_supply_demand_repository import TaipowerSupplyDemandRepository
from shiro_mlops.data.taipower_unit_generation import parse_unit_generation_payload
from shiro_mlops.data.taipower_unit_generation_repository import TaipowerUnitGenerationRepository
from shiro_mlops.raw_backfill.rebuild import AuditItem
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_import.ingestion_tables import clear_ingestion_tables
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    FORECAST_089,
    LOCATIONS,
    OBSERVATIONS,
    REGIONS,
    SUPPLY_DEMAND,
    T0,
    UNITS,
    forecasts,
    observations,
    one_object_of_every_source,
    regions,
    supply_demand,
    units,
)


def ingest(engine: Engine, *responses: RawResponseObject, slot: datetime | None = None) -> None:
    """Store each response as the ingestion assets do, in ``slot`` or the one it was fetched in."""
    for response in responses:
        _ingest(engine, response, slot or response.metadata.slot)


def _ingest(engine: Engine, response: RawResponseObject, slot: datetime | None) -> None:
    source_id = response.metadata.source
    fetched_at = _local(response.metadata.fetched_at)
    content = gzip.decompress(response.body).decode("utf-8-sig")
    if source_id == OBSERVATIONS:
        batch = parse_observation_batch(
            json.loads(content), fetched_at=fetched_at, locations=LOCATIONS
        )
        CWAWeatherStore(engine).upsert_cwa_observation_batch(batch)
        return
    if slot is None:
        release = parse_forecast_release(
            forecast_file_payload(content),
            dataset_id=SOURCE_IMPORTS[source_id].dataset_id or "",
            fetched_at=fetched_at,
            locations=LOCATIONS,
            raw_payload=content,
        )
        CWAWeatherStore(engine).upsert_cwa_forecast_releases([release])
        return
    observed_at = _local(slot)
    if source_id == SUPPLY_DEMAND:
        TaipowerSupplyDemandRepository(engine, auto_init=False).upsert(
            parse_supply_demand_payload(json.loads(content), observed_at=observed_at),
            fetched_at=fetched_at,
        )
    elif source_id == REGIONS:
        TaipowerRegionalSupplyDemandRepository(engine, auto_init=False).upsert(
            parse_regional_supply_demand_csv(content, observed_at=observed_at),
            fetched_at=fetched_at,
        )
    elif source_id == UNITS:
        TaipowerUnitGenerationRepository(engine, auto_init=False).upsert(
            parse_unit_generation_payload(json.loads(content), observed_at=observed_at),
            fetched_at=fetched_at,
        )
    else:
        raise AssertionError(f"no ingestion of {source_id}")


def _local(moment: datetime) -> datetime:
    """The Taiwan-local, timezone-naive time the stores take."""
    return moment.replace(tzinfo=None) + timedelta(hours=8)


def ingest_history(engine: Engine) -> None:
    """Every source, with each way a stored row can differ from the response it came from.

    A forecast version fetched twice; a station whose next response is empty; batch headers
    dated by the migration that made them; rows first stored after their slot had ended; and
    CWA headers first stored a moment after they were fetched.
    """
    ingest(engine, *one_object_of_every_source())
    late = T0 + timedelta(minutes=10)
    ingest(
        engine,
        supply_demand(late, 3100.5),
        regions(late, {"東部": "41.0", "北部": "1200.0", "南部": "800.0", "中部": "910.0"}),
        units(late, {"A": "11", "B": "N/A"}, remark="歲修"),
        slot=T0.replace(second=0) - timedelta(minutes=20),
    )
    hour_later = T0 + timedelta(hours=1)
    ingest(
        engine,
        observations(hour_later, {"466920": "-99", "467490": "23.0"}),
        forecasts(hour_later, {"63000000": "21", "66000000": "22"}),
        forecasts(
            hour_later + timedelta(minutes=1),
            {"63000000": "25", "66000000": "26"},
            issued="2026-12-20T11:00:00+08:00",
        ),
    )
    execute(
        engine,
        "UPDATE raw_taipower_unit_generation_batch SET created_at = '2026-12-24 03:00:00+00:00'",
        "UPDATE raw_cwa_observation_batch SET created_at = '2026-12-20 01:00:06.250000+00:00' "
        "WHERE created_at = '2026-12-20 01:00:05+00:00'",
        "UPDATE raw_cwa_station_observation SET created_at = '2026-12-20 01:00:06.250000+00:00' "
        "WHERE created_at = '2026-12-20 01:00:05+00:00'",
    )


def empty_ingestion_tables(engine: Engine) -> None:
    with engine.begin() as connection:
        clear_ingestion_tables(connection)


def execute(engine: Engine, *statements: str) -> None:
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


@dataclass(frozen=True)
class BrokenRows:
    """A change to ``ingest_history``'s rows, and the one problem it makes."""

    statement: str
    item: AuditItem
    source_id: str
    row: str
    count: int = 1


_FIRST_SLOT = "'2026-12-20 01:00:00+00:00'"
_EARLY_SLOT = "'2026-12-20 00:40:00+00:00'"
_FIRST_VERSION = (
    "F-D0047-089 issued_at=2026-12-20T05:00:00+08:00 source_updated_at=2026-12-20T05:00:00+08:00"
)
_FIRST_VERSION_ROWS = (
    "dataset_id = 'F-D0047-089' AND issued_at = '2026-12-19 21:00:00+00:00'"
    " AND geocode = '66000000'"
)
_FIRST_VERSION_ROW = (
    f"{_FIRST_VERSION} valid_from=2026-12-20T12:00:00+08:00"
    " valid_to=2026-12-20T12:00:00+08:00 geocode=66000000"
)

BROKEN_ROWS = {
    "two snapshots fetched at the same time": BrokenRows(
        "UPDATE raw_taipower_supply_demand_snapshot SET created_at = '2026-12-20 01:00:05+00:00'",
        AuditItem.KEY_COLLISION,
        SUPPLY_DEMAND,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "two regional slots fetched at the same time": BrokenRows(
        "UPDATE raw_taipower_regional_supply_demand_snapshot "
        "SET created_at = '2026-12-20 01:00:05+00:00'",
        AuditItem.KEY_COLLISION,
        REGIONS,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "two unit slots fetched at the same time": BrokenRows(
        "UPDATE raw_taipower_unit_generation_snapshot SET created_at = '2026-12-20 01:00:05+00:00'",
        AuditItem.KEY_COLLISION,
        UNITS,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "two observation batches fetched at the same time": BrokenRows(
        "UPDATE raw_cwa_observation_batch SET created_at = '2026-12-20 01:00:06.250000+00:00'",
        AuditItem.KEY_COLLISION,
        OBSERVATIONS,
        "fetched_at=2026-12-20T10:00:05+08:00",
    ),
    "two forecast versions of a dataset fetched at the same time": BrokenRows(
        "UPDATE raw_cwa_forecast_release SET created_at = '2026-12-20 02:01:05+00:00' "
        "WHERE dataset_id = 'F-D0047-089'",
        AuditItem.KEY_COLLISION,
        FORECAST_089,
        "F-D0047-089 issued_at=2026-12-20T11:00:00+08:00 "
        "source_updated_at=2026-12-20T11:00:00+08:00",
    ),
    "a unit row an earlier response left": BrokenRows(
        "UPDATE raw_taipower_unit_generation_snapshot SET source_time = '2026-12-20 00:50:00+00:00'"
        f" WHERE observed_at = {_FIRST_SLOT} AND unit_name = 'B'",
        AuditItem.UNIT_ROW_FROM_EARLIER_RESPONSE,
        UNITS,
        "observed_at=2026-12-20T09:00:00+08:00 unit_type=燃氣 unit_name=B",
    ),
    "a unit row fetched before its header": BrokenRows(
        "UPDATE raw_taipower_unit_generation_snapshot SET fetched_at = '2026-12-20 01:00:04+00:00'"
        f" WHERE observed_at = {_FIRST_SLOT} AND unit_name = 'B'",
        AuditItem.UNIT_ROW_FROM_EARLIER_RESPONSE,
        UNITS,
        "observed_at=2026-12-20T09:00:00+08:00 unit_type=燃氣 unit_name=B",
    ),
    "a unit row added after its slot's first": BrokenRows(
        "UPDATE raw_taipower_unit_generation_snapshot SET created_at = '2026-12-20 01:02:05+00:00'"
        f" WHERE observed_at = {_FIRST_SLOT} AND unit_name = 'B'",
        AuditItem.UNIT_ROW_ADDED_LATER,
        UNITS,
        "observed_at=2026-12-20T09:00:00+08:00 unit_type=燃氣 unit_name=B",
    ),
    "a unit slot without header": BrokenRows(
        f"DELETE FROM raw_taipower_unit_generation_batch WHERE observed_at = {_FIRST_SLOT}",
        AuditItem.UNIT_SLOT_WITHOUT_HEADER,
        UNITS,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "a station row of no batch": BrokenRows(
        "UPDATE raw_cwa_station_observation SET created_at = '2026-12-20 01:00:07+00:00' "
        "WHERE station_id = '467490'",
        AuditItem.OBSERVATION_WITHOUT_BATCH,
        OBSERVATIONS,
        "observed_at=2026-12-20T09:00:00+08:00 station_id=467490",
    ),
    "an observation batch that lacks every station": BrokenRows(
        """UPDATE raw_cwa_observation_batch SET missing_station_ids = '["466920", "467490"]' """
        "WHERE fetched_at = '2026-12-20 02:00:05+00:00'",
        AuditItem.RESPONSE_WITHOUT_ROWS,
        OBSERVATIONS,
        "fetched_at=2026-12-20T10:00:05+08:00",
    ),
    "a release without township rows": BrokenRows(
        "DELETE FROM raw_cwa_township_forecast WHERE dataset_id = 'F-D0047-089' "
        "AND issued_at = '2026-12-19 21:00:00+00:00'",
        AuditItem.RESPONSE_WITHOUT_ROWS,
        FORECAST_089,
        _FIRST_VERSION,
    ),
    "a township row without release": BrokenRows(
        "DELETE FROM raw_cwa_forecast_release WHERE dataset_id = 'F-D0047-089' "
        "AND issued_at = '2026-12-19 21:00:00+00:00'",
        AuditItem.FORECAST_ROW_WITHOUT_RELEASE,
        FORECAST_089,
        _FIRST_VERSION_ROW.replace("geocode=66000000", "geocode=63000000"),
        count=2,
    ),
    "an empty payload": BrokenRows(
        "UPDATE raw_taipower_supply_demand_snapshot SET raw_payload = NULL "
        f"WHERE observed_at = {_FIRST_SLOT}",
        AuditItem.UNUSABLE_PAYLOAD,
        SUPPLY_DEMAND,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "a payload that is JSON null": BrokenRows(
        "UPDATE raw_cwa_observation_batch SET raw_payload = 'null' "
        "WHERE fetched_at = '2026-12-20 01:00:05+00:00'",
        AuditItem.UNUSABLE_PAYLOAD,
        OBSERVATIONS,
        "fetched_at=2026-12-20T09:00:05+08:00",
    ),
    "a forecast payload that is not text": BrokenRows(
        """UPDATE raw_cwa_forecast_release SET raw_payload = '{"records": {}}' """
        "WHERE dataset_id = 'F-D0047-089' AND issued_at = '2026-12-19 21:00:00+00:00'",
        AuditItem.UNUSABLE_PAYLOAD,
        FORECAST_089,
        _FIRST_VERSION,
    ),
    "a forecast that is not XML": BrokenRows(
        """UPDATE raw_cwa_forecast_release SET raw_payload = '"<cwaopendata>"' """
        "WHERE dataset_id = 'F-D0047-089' AND issued_at = '2026-12-19 21:00:00+00:00'",
        AuditItem.UNUSABLE_PAYLOAD,
        FORECAST_089,
        _FIRST_VERSION,
    ),
    "regions whose source fields differ": BrokenRows(
        "UPDATE raw_taipower_regional_supply_demand_snapshot SET raw_payload = "
        """'{"時間": "20261220T090000", "區域": "中部", "用電(萬瓩)": "900.0"}' """
        f"WHERE observed_at = {_FIRST_SLOT} AND region = '中部'",
        AuditItem.UNUSABLE_PAYLOAD,
        REGIONS,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "a township row fetched before its release": BrokenRows(
        "UPDATE raw_cwa_township_forecast SET fetched_at = '2026-12-20 01:00:05+00:00' "
        f"WHERE {_FIRST_VERSION_ROWS}",
        AuditItem.FORECAST_ROW_FROM_EARLIER_RESPONSE,
        FORECAST_089,
        _FIRST_VERSION_ROW,
    ),
    "a township row added after its release": BrokenRows(
        "UPDATE raw_cwa_township_forecast SET created_at = '2026-12-20 02:00:05+00:00' "
        f"WHERE {_FIRST_VERSION_ROWS}",
        AuditItem.FORECAST_ROW_ADDED_LATER,
        FORECAST_089,
        _FIRST_VERSION_ROW,
    ),
    "regions of one slot first stored at different times": BrokenRows(
        "UPDATE raw_taipower_regional_supply_demand_snapshot "
        "SET created_at = '2026-12-20 01:10:06+00:00' "
        f"WHERE observed_at = {_EARLY_SLOT} AND region = '東部'",
        AuditItem.REGIONAL_SLOT_MIXED_CREATED_AT,
        REGIONS,
        "observed_at=2026-12-20T08:40:00+08:00",
    ),
    "regions of one slot with different source times": BrokenRows(
        "UPDATE raw_taipower_regional_supply_demand_snapshot "
        "SET source_time = '2026-12-20 00:50:00+00:00' "
        f"WHERE observed_at = {_EARLY_SLOT} AND region = '東部'",
        AuditItem.REGIONAL_SLOT_MIXED_SOURCE_TIME,
        REGIONS,
        "observed_at=2026-12-20T08:40:00+08:00",
    ),
    "a snapshot without created_at": BrokenRows(
        "UPDATE raw_taipower_supply_demand_snapshot SET created_at = NULL "
        f"WHERE observed_at = {_FIRST_SLOT}",
        AuditItem.UNUSABLE_TIME,
        SUPPLY_DEMAND,
        "observed_at=2026-12-20T09:00:00+08:00",
    ),
    "a slot between two seconds": BrokenRows(
        "UPDATE raw_taipower_supply_demand_snapshot "
        f"SET observed_at = '2026-12-20 01:00:00.500000+00:00' WHERE observed_at = {_FIRST_SLOT}",
        AuditItem.UNUSABLE_TIME,
        SUPPLY_DEMAND,
        "observed_at=2026-12-20T09:00:00.500000+08:00",
    ),
}
"""One of each way rows cannot be backfilled as they are (docs/reference/data-contracts.md)."""
