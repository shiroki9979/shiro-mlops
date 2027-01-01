"""Raw-response objects of every source, and an object source tests can fail and count."""

import csv
import hashlib
import io
import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine, ExceptionContext

from shiro_mlops.data.cwa_client import CWALocation
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_import.object_sources import (
    ListedObject,
    ListingFailedError,
    MirrorWriteError,
    ReadFailedError,
    StoredObject,
)
from shiro_mlops.raw_responses.objects import (
    FormatCheck,
    Origin,
    Provenance,
    RawResponseObject,
    build_object,
)
from shiro_mlops.raw_responses.sources import Source, load_sources

SOURCES = load_sources()
SUPPLY_DEMAND = "taipower_supply_demand"
REGIONS = "taipower_regional_supply_demand"
UNITS = "taipower_unit_generation"
OBSERVATIONS = "cwa_observation"
FORECAST_089 = "cwa_forecast_f_d0047_089"
FORECAST_091 = "cwa_forecast_f_d0047_091"

LOCATIONS = {
    "Taipei": CWALocation("Taipei", "466920", "63000000"),
    "Taichung": CWALocation("Taichung", "467490", "66000000"),
}
T0 = datetime(2026, 12, 20, 1, 0, 5, tzinfo=UTC)
"""09:00:05 in Taiwan: the first fetch time, five seconds into the 09:00 slot."""


def raw_object(source_id: str, fetched_at: datetime, raw: bytes) -> RawResponseObject:
    return build_object(
        SOURCES[source_id],
        fetched_at,
        raw,
        FormatCheck.MATCH,
        Provenance(Origin.CLOUD_FETCH, "test"),
    )


def supply_demand(fetched_at: datetime, load: float = 3000.0) -> RawResponseObject:
    document = {"records": [{"curr_load": str(load), "curr_util_rate": "80.5"}]}
    return raw_object(SUPPLY_DEMAND, fetched_at, json.dumps(document).encode())


def regions(
    fetched_at: datetime, loads: Mapping[str, str], *, measured: datetime | None = None
) -> RawResponseObject:
    """The regional response fetched at ``fetched_at``; ``measured`` is its own (source) time."""
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(["時間", "區域", "發電(萬瓩)", "用電(萬瓩)"])
    local = (measured or fetched_at) + timedelta(hours=8)
    for region, load in loads.items():
        writer.writerow([f"{local:%Y%m%dT%H%M}00", region, "1000.0", load])
    return raw_object(REGIONS, fetched_at, b"\xef\xbb\xbf" + text.getvalue().encode())


def units(
    fetched_at: datetime,
    generation_mw: Mapping[str, str],
    *,
    remark: str = "",
    measured: datetime | None = None,
) -> RawResponseObject:
    """The unit response fetched at ``fetched_at``; ``measured`` is its own (source) time."""
    document = {
        "DateTime": f"{(measured or fetched_at) + timedelta(hours=8):%Y-%m-%dT%H:%M}:00",
        "aaData": [
            {
                "機組類型": "燃氣",
                "機組名稱": name,
                "裝置容量(MW)": "500",
                "淨發電量(MW)": value,
                "備註": remark,
            }
            for name, value in generation_mw.items()
        ],
    }
    return raw_object(UNITS, fetched_at, json.dumps(document, ensure_ascii=False).encode())


def observations(
    fetched_at: datetime,
    temperatures: Mapping[str, str],
    observed: str = "2026-12-20T09:00:00+08:00",
) -> RawResponseObject:
    stations = [
        {
            "StationId": station_id,
            "StationName": station_id,
            "ObsTime": {"DateTime": observed},
            "WeatherElement": {"AirTemperature": temperature, "RelativeHumidity": "70"},
        }
        for station_id, temperature in temperatures.items()
    ]
    return raw_object(
        OBSERVATIONS, fetched_at, json.dumps({"records": {"Station": stations}}).encode()
    )


def forecasts(
    fetched_at: datetime,
    temperatures: Mapping[str, str],
    *,
    source_id: str = FORECAST_089,
    issued: str = "2026-12-20T05:00:00+08:00",
) -> RawResponseObject:
    townships = "".join(
        f"""<Location><LocationName>{geocode}</LocationName><Geocode>{geocode}</Geocode>
        <WeatherElement><ElementName>溫度</ElementName><Time>
        <DataTime>2026-12-20T12:00:00+08:00</DataTime>
        <ElementValue><Temperature>{temperature}</Temperature></ElementValue>
        </Time></WeatherElement></Location>"""
        for geocode, temperature in temperatures.items()
    )
    document = f"""<?xml version="1.0" encoding="UTF-8"?><cwaopendata><Dataset>
    <DatasetInfo><IssueTime>{issued}</IssueTime><Update>{issued}</Update></DatasetInfo>
    <Locations>{townships}</Locations></Dataset></cwaopendata>"""
    return raw_object(source_id, fetched_at, document.encode())


def one_object_of_every_source(fetched_at: datetime = T0) -> list[RawResponseObject]:
    """Six complete responses fetched at the same moment."""
    return [
        supply_demand(fetched_at),
        regions(fetched_at, {"北部": "1100.0", "中部": "900.0"}),
        units(fetched_at, {"A": "10", "B": "20"}),
        observations(fetched_at, {"466920": "20.0", "467490": "22.0"}),
        forecasts(fetched_at, {"63000000": "20", "66000000": "22"}),
        forecasts(fetched_at, {"63000000": "18", "66000000": "19"}, source_id=FORECAST_091),
    ]


def overlapping_objects() -> list[RawResponseObject]:
    """Every source, with several objects in one slot and one forecast version fetched repeatedly.

    Later responses change values, empty them, and lack rows earlier ones had, so the rows
    depend on every object and not only on the last one.
    """
    second, third = T0 + timedelta(minutes=2), T0 + timedelta(minutes=4)
    next_slot = T0 + timedelta(minutes=10)
    return [
        supply_demand(T0, 3000.0),
        supply_demand(second, 3001.0),
        supply_demand(next_slot, 3002.0),
        regions(T0, {"北部": "1100.0", "東部": "40.0"}),
        regions(second, {"北部": "1101.0", "中部": "not a number"}),
        units(T0, {"A": "10", "B": "20"}),
        units(second, {"A": "11"}),
        units(next_slot, {"A": "12", "B": "N/A"}),
        observations(T0, {"466920": "20.0", "467490": "22.0"}),
        observations(second, {"466920": "-99"}),
        observations(third, {"466920": "21.0"}),
        forecasts(T0, {"63000000": "20", "66000000": "22"}),
        forecasts(second, {"63000000": "21"}),
        forecasts(third, {"63000000": "-99"}),
        forecasts(T0, {"63000000": "18", "66000000": "19"}, source_id=FORECAST_091),
        raw_object(OBSERVATIONS, next_slot, b"<html>maintenance</html>"),
    ]


def refuse_rows(
    patch: pytest.MonkeyPatch, refused: RawResponseObject, error: Exception | None = None
) -> None:
    """Make the database refuse the rows of ``refused`` once it has taken them.

    The statement that fails is a real one, against a CHECK constraint both dialects hold, so the
    transaction fails as it does for a value too long for its column. ``error`` is raised
    instead, for what a driver rejects before sending it.
    """
    source_id = refused.metadata.source
    declared = SOURCE_IMPORTS[source_id]
    refused_at = refused.metadata.fetched_at.replace(tzinfo=None) + timedelta(hours=8)

    def write(conn: Connection, rows: Any, fetched_at: datetime) -> None:
        declared.write(conn, rows, fetched_at)
        if fetched_at != refused_at:
            return
        if error is not None:
            raise error
        conn.execute(
            text(
                "INSERT INTO raw_import_status (source_id, state, unparseable_count) "
                "VALUES ('refused', :state, 0)"
            ),
            {"state": "s3cr3t value"},
        )

    patch.setitem(SOURCE_IMPORTS, source_id, replace(declared, write=write))


def refuse_last_import(engine: Engine) -> None:
    """Make the SQLite database refuse to record how an import ended, quoting a password."""
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER refuse_last_import BEFORE INSERT ON raw_import_last_outcome "
            "BEGIN SELECT RAISE(ABORT, 'refused for operator:s3cr3t@db'); END"
        )


@contextmanager
def connection_lost_at_an_error(engine: Engine) -> Iterator[None]:
    """A failing statement takes its session along: rolled back, and its connection invalidated."""

    def lost(context: ExceptionContext) -> None:
        context.is_disconnect = True
        if context.connection is not None:
            context.connection.connection.rollback()

    event.listen(engine, "handle_error", lost)
    try:
        yield
    finally:
        event.remove(engine, "handle_error", lost)


@dataclass
class FakeObjects:
    """An object source in memory that can fail, and that records every listing and read.

    ``unkeepable`` are the keys a full disk under the mirror keeps from being stored.
    """

    objects: dict[str, StoredObject] = field(default_factory=dict)
    offline: bool = False
    failing_listings: set[str] = field(default_factory=set)
    failing_reads: set[str] = field(default_factory=set)
    unkeepable: set[str] = field(default_factory=set)
    before_read: Any = None
    listings: list[tuple[str, str | None]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)

    def add(self, *objects: RawResponseObject) -> None:
        for obj in objects:
            self.objects[obj.key] = StoredObject(obj.body, obj.metadata.to_mapping())

    def overwrite(self, source_id: str) -> None:
        """Change every object of the source in place, so listings disagree with the ledger."""
        keys = [key for key in self.objects if key.startswith(f"source={source_id}/")]
        if not keys:
            raise AssertionError(f"no object of {source_id} to change")
        for key in keys:
            stored = self.objects[key]
            self.objects[key] = StoredObject(stored.body + b"\0", stored.metadata)

    def list_objects(self, source: Source, after: str | None) -> Iterator[ListedObject]:
        self.listings.append((source.id, after))
        if source.id in self.failing_listings:
            raise ListingFailedError("ListObjectsV2 failed: EndpointConnectionError")
        for key in sorted(self.objects):
            if key.startswith(f"source={source.id}/") and (after is None or key > after):
                body = self.objects[key].body
                yield ListedObject(key, hashlib.md5(body).hexdigest(), len(body))

    def read(self, listed: ListedObject) -> StoredObject:
        if self.before_read is not None:
            self.before_read(listed)
        if listed.key in self.failing_reads or listed.key not in self.objects:
            raise ReadFailedError(f"GetObject {listed.key} failed: ReadTimeoutError")
        if listed.key in self.unkeepable:
            raise MirrorWriteError(f"cannot keep {listed.key} in the mirror: disk full")
        self.reads.append(listed.key)
        return self.objects[listed.key]


def objects_holding(objects: Sequence[RawResponseObject]) -> FakeObjects:
    source = FakeObjects()
    source.add(*objects)
    return source
