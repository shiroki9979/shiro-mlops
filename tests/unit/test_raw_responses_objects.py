"""Raw-response object keys, slots and metadata encoding."""

import gzip
import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from shiro_mlops.raw_responses.objects import (
    FormatCheck,
    ObjectMetadata,
    Origin,
    Provenance,
    build_object,
    object_key,
)
from shiro_mlops.raw_responses.sources import load_sources

SOURCES = load_sources()
TAIPOWER = SOURCES["taipower_supply_demand"]
REGIONAL = SOURCES["taipower_regional_supply_demand"]
FORECAST = SOURCES["cwa_forecast_f_d0047_089"]


def test_key_names_the_source_utc_date_and_microsecond_fetch_time() -> None:
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, 123456, tzinfo=UTC)

    assert object_key(TAIPOWER, fetched_at) == (
        "source=taipower_supply_demand/date=2026-12-28/20261228T155530.123456Z.json.gz"
    )


def test_key_uses_the_utc_date_and_the_format_extension() -> None:
    taipei = timezone(timedelta(hours=8))
    fetched_at = datetime(2026, 12, 29, 7, 40, 0, tzinfo=taipei)

    assert object_key(FORECAST, fetched_at) == (
        "source=cwa_forecast_f_d0047_089/date=2026-12-28/20261228T234000.000000Z.xml.gz"
    )
    assert object_key(REGIONAL, fetched_at).endswith(".csv.gz")


def test_keys_sort_in_fetch_time_order() -> None:
    start = datetime(2026, 12, 28, 23, 59, 59, 999999, tzinfo=UTC)
    times = [start + timedelta(microseconds=step) for step in (0, 1, 10, 1_000_000, 86_400_000_000)]

    keys = [object_key(TAIPOWER, moment) for moment in times]

    assert keys == sorted(keys)


def test_a_naive_fetch_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        object_key(TAIPOWER, datetime(2026, 12, 28, 15, 55, 30))


def test_the_taipower_slot_is_the_fetch_time_floored_to_ten_minutes() -> None:
    raw = b'{"records": []}'
    fetched_at = datetime(2026, 12, 28, 15, 59, 59, 999999, tzinfo=UTC)

    taipower = build_object(
        TAIPOWER, fetched_at, raw, FormatCheck.MATCH, Provenance(Origin.LOCAL_FETCH, "0.4.0")
    )
    cwa = build_object(
        FORECAST, fetched_at, b"<a/>", FormatCheck.MATCH, Provenance(Origin.LOCAL_FETCH, "0.4.0")
    )

    assert taipower.metadata.slot == datetime(2026, 12, 28, 15, 50, tzinfo=UTC)
    assert cwa.metadata.slot is None


def test_an_object_holds_the_gzipped_raw_bytes_and_their_digest() -> None:
    raw = "\ufeff時間,北部\r\n1,2\r\n".encode()
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, 123456, tzinfo=UTC)

    built = build_object(
        REGIONAL, fetched_at, raw, FormatCheck.MISMATCH, Provenance(Origin.CLOUD_FETCH, "abc1234")
    )

    assert gzip.decompress(built.body) == raw
    assert built.key == object_key(REGIONAL, fetched_at)
    assert built.metadata == ObjectMetadata(
        source="taipower_regional_supply_demand",
        fetched_at=fetched_at,
        slot=datetime(2026, 12, 28, 15, 50, tzinfo=UTC),
        source_url=REGIONAL.url,
        content_sha256=hashlib.sha256(raw).hexdigest(),
        format_check=FormatCheck.MISMATCH,
        origin=Origin.CLOUD_FETCH,
        code_version="abc1234",
    )


def test_metadata_encodes_to_ascii_strings_with_the_documented_names() -> None:
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, 123456, tzinfo=UTC)
    built = build_object(
        TAIPOWER, fetched_at, b"{}", FormatCheck.MATCH, Provenance(Origin.LOCAL_FETCH, "0.4.0")
    )

    assert built.metadata.to_mapping() == {
        "schema-version": "1",
        "source": "taipower_supply_demand",
        "fetched-at": "2026-12-28T15:55:30.123456Z",
        "slot": "2026-12-28T15:50:00Z",
        "source-url": TAIPOWER.url,
        "content-sha256": hashlib.sha256(b"{}").hexdigest(),
        "format-check": "match",
        "origin": "local_fetch",
        "code-version": "0.4.0",
    }


def test_cwa_metadata_has_no_slot_entry() -> None:
    fetched_at = datetime(2026, 12, 28, 15, 40, 1, tzinfo=UTC)
    built = build_object(
        FORECAST, fetched_at, b"<a/>", FormatCheck.MATCH, Provenance(Origin.CLOUD_FETCH, "v")
    )

    assert "slot" not in built.metadata.to_mapping()
    assert built.metadata.to_mapping()["source-url"] == FORECAST.url


@pytest.mark.parametrize("source_id", [TAIPOWER.id, FORECAST.id])
def test_metadata_reads_back_equal_to_what_was_encoded(source_id: str) -> None:
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, 5, tzinfo=UTC)
    source = SOURCES[source_id]
    built = build_object(
        source, fetched_at, b"x", FormatCheck.MISMATCH, Provenance(Origin.BACKFILL, "v1")
    )

    assert ObjectMetadata.from_mapping(built.metadata.to_mapping()) == built.metadata


def test_backfilled_metadata_keeps_its_own_slot_and_the_rows_original_fetch_time() -> None:
    fetched_at = datetime(2026, 12, 28, 16, 0, 2, tzinfo=UTC)
    built = build_object(
        TAIPOWER, fetched_at, b"{}", FormatCheck.MATCH, Provenance(Origin.BACKFILL, "0.4.0")
    )
    backfilled = replace(
        built.metadata,
        slot=datetime(2026, 12, 28, 15, 50, tzinfo=UTC),
        original_fetched_at=datetime(2026, 12, 28, 18, 40, 1, 5, tzinfo=UTC),
    )

    mapping = backfilled.to_mapping()

    assert mapping["slot"] == "2026-12-28T15:50:00Z"
    assert mapping["original-fetched-at"] == "2026-12-28T18:40:01.000005Z"
    assert ObjectMetadata.from_mapping(mapping) == backfilled
    assert "original-fetched-at" not in built.metadata.to_mapping()


def test_the_three_origins_are_defined() -> None:
    assert {origin.value for origin in Origin} == {"cloud_fetch", "local_fetch", "backfill"}


@pytest.mark.parametrize(
    "change",
    [
        {"schema-version": "2"},
        {"format-check": "maybe"},
        {"origin": "manual"},
        {"fetched-at": "2026-12-28 15:55:30"},
        {"unexpected": "x"},
    ],
)
def test_unreadable_metadata_is_rejected(change: dict[str, str]) -> None:
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, tzinfo=UTC)
    mapping = build_object(
        TAIPOWER, fetched_at, b"{}", FormatCheck.MATCH, Provenance(Origin.LOCAL_FETCH, "v")
    ).metadata.to_mapping()

    with pytest.raises(ValueError):
        ObjectMetadata.from_mapping({**mapping, **change})


def test_a_non_ascii_code_version_is_rejected() -> None:
    fetched_at = datetime(2026, 12, 28, 15, 55, 30, tzinfo=UTC)

    with pytest.raises(ValueError, match="ASCII"):
        build_object(
            TAIPOWER, fetched_at, b"{}", FormatCheck.MATCH, Provenance(Origin.CLOUD_FETCH, "版本")
        )
