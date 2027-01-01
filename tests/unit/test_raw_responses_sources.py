"""The raw-response source list: the six sources, and lists that fail to load."""

import json
from pathlib import Path
from typing import Any

import pytest

from shiro_mlops.raw_responses.sources import (
    SOURCE_LIST_PATH,
    Format,
    SourceListError,
    load_sources,
)

SOURCE_IDS = {
    "taipower_supply_demand",
    "taipower_regional_supply_demand",
    "taipower_unit_generation",
    "cwa_observation",
    "cwa_forecast_f_d0047_089",
    "cwa_forecast_f_d0047_091",
}


def _write_list(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _shipped_document() -> dict[str, Any]:
    document: dict[str, Any] = json.loads(SOURCE_LIST_PATH.read_text(encoding="utf-8"))
    return document


def _with_source_change(**change: Any) -> dict[str, Any]:
    document = _shipped_document()
    document["sources"][0].update(change)
    return document


def test_the_shipped_list_has_exactly_the_six_sources() -> None:
    sources = load_sources()

    assert set(sources) == SOURCE_IDS


def test_sources_keep_the_current_clients_urls_formats_timeouts_and_schedules() -> None:
    sources = load_sources()

    taipower = sources["taipower_supply_demand"]
    assert taipower.url == (
        "https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json"
    )
    assert taipower.format is Format.JSON
    assert taipower.request_timeout_seconds == 10
    assert taipower.download_timeout_seconds is None
    assert taipower.cron_minute == "*/10"
    assert taipower.retry_wait_seconds == (10, 20, 40)
    assert taipower.has_slot
    assert not taipower.requires_cwa_api_key

    regional = sources["taipower_regional_supply_demand"]
    assert regional.url.endswith("/d006019/001.csv")
    assert regional.format is Format.CSV
    assert sources["taipower_unit_generation"].url.endswith("/d006001/001.json")

    observation = sources["cwa_observation"]
    assert observation.url == "https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001"
    assert observation.format is Format.JSON
    assert observation.cron_minute == "10"
    assert observation.retry_wait_seconds == (30, 60, 120)
    assert observation.requires_cwa_api_key
    assert not observation.has_slot
    assert observation.redirect_host is None

    forecast = sources["cwa_forecast_f_d0047_091"]
    assert forecast.url == "https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/F-D0047-091"
    assert forecast.format is Format.XML
    assert forecast.request_timeout_seconds == 10
    assert forecast.download_timeout_seconds == 60
    assert forecast.cron_minute == "40"
    assert forecast.redirect_host == "cwaopendata.s3.ap-northeast-1.amazonaws.com"


def test_waits_add_up_to_the_agreed_offsets_from_the_first_attempt() -> None:
    sources = load_sources()

    for source in sources.values():
        offsets = [sum(source.retry_wait_seconds[: n + 1]) for n in range(3)]
        expected = [10, 30, 70] if source.id.startswith("taipower_") else [30, 90, 210]
        assert offsets == expected, source.id
        assert source.max_attempts == 4


def test_each_source_says_after_how_long_without_a_success_to_notify() -> None:
    assert {id_: source.notify_after_minutes for id_, source in load_sources().items()} == {
        "taipower_supply_demand": 60,
        "taipower_regional_supply_demand": 60,
        "taipower_unit_generation": 60,
        "cwa_observation": 180,
        "cwa_forecast_f_d0047_089": 180,
        "cwa_forecast_f_d0047_091": 180,
    }


@pytest.mark.parametrize("minutes", [5, 1440])
def test_a_notification_threshold_may_be_five_minutes_to_one_day(
    tmp_path: Path, minutes: int
) -> None:
    sources = load_sources(_write_list(tmp_path, _with_source_change(notify_after_minutes=minutes)))

    assert sources["taipower_supply_demand"].notify_after_minutes == minutes


@pytest.mark.parametrize("minutes", [0, -5, 7, 61, 1445, 60.0, "60", True, None])
def test_an_invalid_notification_threshold_fails_to_load(tmp_path: Path, minutes: Any) -> None:
    with pytest.raises(SourceListError, match="notify_after_minutes"):
        load_sources(_write_list(tmp_path, _with_source_change(notify_after_minutes=minutes)))


@pytest.mark.parametrize(
    "missing",
    [
        "id",
        "url",
        "format",
        "cron_minute",
        "retry_wait_seconds",
        "download_timeout_seconds",
        "notify_after_minutes",
    ],
)
def test_a_source_missing_a_field_fails_to_load(tmp_path: Path, missing: str) -> None:
    document = _shipped_document()
    del document["sources"][0][missing]

    with pytest.raises(SourceListError, match=missing):
        load_sources(_write_list(tmp_path, document))


def test_an_unknown_format_fails_to_load(tmp_path: Path) -> None:
    with pytest.raises(SourceListError, match="format"):
        load_sources(_write_list(tmp_path, _with_source_change(format="yaml")))


@pytest.mark.parametrize(
    "waits",
    [[], [10, 20, 40, 80], [10, 0, 40], [10, -5], [10.5], ["10"], [True], "10", None],
)
def test_invalid_retry_waits_fail_to_load(tmp_path: Path, waits: Any) -> None:
    with pytest.raises(SourceListError, match="retry_wait_seconds"):
        load_sources(_write_list(tmp_path, _with_source_change(retry_wait_seconds=waits)))


@pytest.mark.parametrize("minute", ["*/7", "60", "-1", "*", "5,35", "", 10])
def test_a_cron_minute_outside_the_supported_forms_fails_to_load(
    tmp_path: Path, minute: Any
) -> None:
    with pytest.raises(SourceListError, match="cron_minute"):
        load_sources(_write_list(tmp_path, _with_source_change(cron_minute=minute)))


def test_an_unknown_field_fails_to_load(tmp_path: Path) -> None:
    with pytest.raises(SourceListError, match="unexpected"):
        load_sources(_write_list(tmp_path, _with_source_change(headers={"X": "1"})))


def test_a_duplicate_source_id_fails_to_load(tmp_path: Path) -> None:
    document = _shipped_document()
    document["sources"].append(dict(document["sources"][0]))

    with pytest.raises(SourceListError, match="duplicate"):
        load_sources(_write_list(tmp_path, document))


@pytest.mark.parametrize(
    "url",
    [
        "http://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001",
        "https://example.com/api/v1/rest/datastore/O-A0001-001",
        "https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001?Authorization=x",
    ],
)
def test_a_keyed_source_outside_the_cwa_api_host_fails_to_load(tmp_path: Path, url: str) -> None:
    document = _shipped_document()
    observation = next(s for s in document["sources"] if s["id"] == "cwa_observation")
    observation["url"] = url

    with pytest.raises(SourceListError, match="cwa_observation"):
        load_sources(_write_list(tmp_path, document))


def test_a_redirect_without_the_cwa_api_key_fails_to_load(tmp_path: Path) -> None:
    document = _with_source_change(
        redirect_host="cwaopendata.s3.ap-northeast-1.amazonaws.com", download_timeout_seconds=60
    )

    with pytest.raises(SourceListError, match="redirect_host"):
        load_sources(_write_list(tmp_path, document))


def _forecast_change(document: dict[str, Any], **change: Any) -> dict[str, Any]:
    forecast = next(s for s in document["sources"] if s["redirect_host"] is not None)
    forecast.update(change)
    return document


@pytest.mark.parametrize("timeout", [None, 0, -1, 60.5, "60", True])
def test_a_redirecting_source_needs_a_positive_download_timeout(
    tmp_path: Path, timeout: Any
) -> None:
    document = _forecast_change(_shipped_document(), download_timeout_seconds=timeout)

    with pytest.raises(SourceListError, match="download_timeout_seconds"):
        load_sources(_write_list(tmp_path, document))


def test_a_download_timeout_without_a_redirect_fails_to_load(tmp_path: Path) -> None:
    document = _with_source_change(download_timeout_seconds=60)

    with pytest.raises(SourceListError, match="download_timeout_seconds"):
        load_sources(_write_list(tmp_path, document))


def test_a_list_that_is_not_json_fails_to_load(tmp_path: Path) -> None:
    path = tmp_path / "sources.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(SourceListError):
        load_sources(path)
