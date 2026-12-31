"""Fetching one source: what is saved, what is retried, and what never reaches logs."""

import gzip
import logging
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination, ObjectExistsError
from shiro_mlops.raw_responses.fetch import FetchFailedError, fetch_source
from shiro_mlops.raw_responses.http import Response
from shiro_mlops.raw_responses.objects import FormatCheck, Origin
from shiro_mlops.raw_responses.sources import Source, load_sources
from tests.raw_response_fakes import FakeClock, FakeTransport, Sleeps, ok, redirect, status

SOURCES = load_sources()
API_KEY = "CWA-SECRET-KEY-0123"
STORAGE_URL = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Forecast/F-D0047-089.xml"
FORECAST_XML = b"<?xml version='1.0' encoding='UTF-8'?><cwaopendata><Dataset/></cwaopendata>"
TAIPOWER_JSON = b'{"records": [{"name": "\xe5\x8c\x97"}]}'
REGIONAL_CSV = "\ufeff時間,北部,中部\n20260905T173000,1155.4,1091.7\n".encode()
MAINTENANCE_PAGE = (
    b"<!DOCTYPE html>\n<html>\n<head>\n<meta charset=utf-8>\n"
    b'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    b"<title>\xe7\xb3\xbb\xe7\xb5\xb1\xe7\xb6\xad\xe8\xad\xb7</title>\n</head>\n"
    b"<body><p>Service maintenance, please retry later.</p></body>\n</html>\n"
)
# Nested past the interpreter's recursion limit: json.loads raises RecursionError, not ValueError.
TOO_DEEP_JSON = b"[" * 200_000


def _fetch(
    source: Source,
    replies: list[Response | Exception],
    root: Path,
    *,
    start: datetime = datetime(2026, 12, 28, 15, 55, 30, tzinfo=UTC),
    delay: timedelta = timedelta(milliseconds=250),
    api_key: str | None = API_KEY,
) -> tuple[list[str], FakeTransport, Sleeps]:
    clock = FakeClock(start)
    transport = FakeTransport(clock, replies, delay)
    sleeps = Sleeps()
    result = fetch_source(
        source,
        destination=LocalDirectoryDestination(root),
        origin=Origin.LOCAL_FETCH,
        code_version="0.4.0",
        transport=transport,
        api_key=api_key if source.requires_cwa_api_key else None,
        clock=clock,
        sleep=sleeps,
    )
    return list(result.keys), transport, sleeps


def _stored(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*.gz"))


def test_a_first_good_response_is_saved_once_without_waiting(tmp_path: Path) -> None:
    keys, transport, sleeps = _fetch(
        SOURCES["taipower_supply_demand"], [ok(TAIPOWER_JSON)], tmp_path
    )

    assert len(keys) == 1
    assert gzip.decompress((tmp_path / keys[0]).read_bytes()) == TAIPOWER_JSON
    assert (
        LocalDirectoryDestination(tmp_path).read_metadata(keys[0]).format_check is FormatCheck.MATCH
    )
    assert sleeps.waits == []
    assert [call.params for call in transport.calls] == [{}]
    assert [call.timeout for call in transport.calls] == [10]


def test_the_fetch_time_is_when_the_response_arrived_not_when_the_run_started(
    tmp_path: Path,
) -> None:
    started = datetime(2026, 12, 28, 15, 59, 58, 500000, tzinfo=UTC)

    keys, _, _ = _fetch(
        SOURCES["taipower_regional_supply_demand"],
        [ok(REGIONAL_CSV)],
        tmp_path,
        start=started,
        delay=timedelta(seconds=3),
    )

    metadata = LocalDirectoryDestination(tmp_path).read_metadata(keys[0])
    assert metadata.fetched_at == datetime(2026, 12, 28, 16, 0, 1, 500000, tzinfo=UTC)
    assert metadata.slot == datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
    assert keys[0].endswith("/20261228T160001.500000Z.csv.gz")


def test_a_delayed_run_writes_the_slot_it_actually_fetched(tmp_path: Path) -> None:
    scheduled = datetime(2026, 12, 28, 15, 50, tzinfo=UTC)
    resent = scheduled + timedelta(minutes=10, seconds=42)

    keys, _, _ = _fetch(
        SOURCES["taipower_unit_generation"], [ok(TAIPOWER_JSON)], tmp_path, start=resent
    )

    assert LocalDirectoryDestination(tmp_path).read_metadata(keys[0]).slot == datetime(
        2026, 12, 28, 16, 0, tzinfo=UTC
    )


def test_cwa_objects_have_no_slot(tmp_path: Path) -> None:
    keys, _, _ = _fetch(SOURCES["cwa_observation"], [ok(b'{"records": {}}')], tmp_path)

    assert LocalDirectoryDestination(tmp_path).read_metadata(keys[0]).slot is None


@pytest.mark.parametrize(
    ("source_id", "error_page", "good"),
    [
        ("taipower_supply_demand", MAINTENANCE_PAGE, TAIPOWER_JSON),
        ("taipower_regional_supply_demand", MAINTENANCE_PAGE, REGIONAL_CSV),
        ("cwa_forecast_f_d0047_089", MAINTENANCE_PAGE, FORECAST_XML),
        ("taipower_supply_demand", TOO_DEEP_JSON, TAIPOWER_JSON),
    ],
    ids=["json", "csv", "xml", "json-too-deep"],
)
def test_an_error_page_served_as_200_is_saved_as_a_mismatch_and_retried(
    tmp_path: Path, source_id: str, error_page: bytes, good: bytes
) -> None:
    source = SOURCES[source_id]
    replies: list[Response | Exception] = [ok(error_page), ok(good)]
    if source.redirect_host is not None:
        replies = [redirect(STORAGE_URL), ok(error_page), redirect(STORAGE_URL), ok(good)]

    keys, _, sleeps = _fetch(source, replies, tmp_path)

    destination = LocalDirectoryDestination(tmp_path)
    assert [destination.read_metadata(key).format_check for key in keys] == [
        FormatCheck.MISMATCH,
        FormatCheck.MATCH,
    ]
    assert [gzip.decompress((tmp_path / key).read_bytes()) for key in keys] == [error_page, good]
    assert sleeps.waits == [source.retry_wait_seconds[0]]


def test_non_200_responses_and_errors_are_not_saved_and_waits_follow_the_list(
    tmp_path: Path,
) -> None:
    source = SOURCES["taipower_supply_demand"]

    keys, _, sleeps = _fetch(
        source,
        [status(503, MAINTENANCE_PAGE), TimeoutError("timed out"), status(404), ok(TAIPOWER_JSON)],
        tmp_path,
    )

    assert len(keys) == 1
    assert _stored(tmp_path) == [tmp_path / keys[0]]
    assert sleeps.waits == [10, 20, 40]


def test_exhausted_retries_raise_and_save_only_the_200s(tmp_path: Path) -> None:
    source = SOURCES["cwa_observation"]

    with pytest.raises(FetchFailedError, match="cwa_observation"):
        _fetch(
            source,
            [status(500), ok(MAINTENANCE_PAGE), ConnectionResetError(), status(502)],
            tmp_path,
        )

    assert len(_stored(tmp_path)) == 1


def test_waits_before_each_retry_are_the_source_list_values(tmp_path: Path) -> None:
    source = SOURCES["cwa_observation"]
    sleeps = Sleeps()
    clock = FakeClock(datetime(2026, 12, 28, 15, 10, tzinfo=UTC))

    with pytest.raises(FetchFailedError):
        fetch_source(
            source,
            destination=LocalDirectoryDestination(tmp_path),
            origin=Origin.LOCAL_FETCH,
            code_version="0.4.0",
            transport=FakeTransport(clock, [status(500)] * 4),
            api_key=API_KEY,
            clock=clock,
            sleep=sleeps,
        )

    assert sleeps.waits == [30, 60, 120]


def test_a_write_to_a_taken_key_ends_the_run_with_an_error(tmp_path: Path) -> None:
    source = SOURCES["taipower_supply_demand"]
    _fetch(source, [ok(TAIPOWER_JSON)], tmp_path)

    with pytest.raises(ObjectExistsError):
        _fetch(source, [ok(b"[]")], tmp_path)

    assert len(_stored(tmp_path)) == 1


def test_the_cwa_key_goes_only_to_the_api_host_and_never_to_the_redirect(tmp_path: Path) -> None:
    source = SOURCES["cwa_forecast_f_d0047_089"]

    keys, transport, _ = _fetch(source, [redirect(STORAGE_URL), ok(FORECAST_XML)], tmp_path)

    assert [(call.url, call.params, call.timeout) for call in transport.calls] == [
        (source.url, {"Authorization": API_KEY}, 10),
        (STORAGE_URL, {}, 60),
    ]
    assert LocalDirectoryDestination(tmp_path).read_metadata(keys[0]).source_url == source.url


@pytest.mark.parametrize(
    "location",
    [
        "https://attacker.example.com/F-D0047-089.xml",
        "http://cwaopendata.s3.ap-northeast-1.amazonaws.com/F-D0047-089.xml",
        "https://cwaopendata.s3.ap-northeast-1.amazonaws.com:8443/F-D0047-089.xml",
        "https://user@cwaopendata.s3.ap-northeast-1.amazonaws.com/F-D0047-089.xml",
        "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/F-D0047-089.xml?Authorization=x",
        "https://cwaopendata.s3.ap-northeast-1.amazonaws.com.attacker.example.com/x.xml",
        "/relative/F-D0047-089.xml",
    ],
)
def test_a_redirect_to_an_unapproved_target_is_not_followed_or_saved(
    tmp_path: Path, location: str
) -> None:
    source = SOURCES["cwa_forecast_f_d0047_089"]

    with pytest.raises(FetchFailedError):
        _fetch(source, [redirect(location)] * 4, tmp_path)

    assert _stored(tmp_path) == []


def test_a_forecast_file_api_answer_other_than_302_is_not_followed(tmp_path: Path) -> None:
    source = SOURCES["cwa_forecast_f_d0047_091"]

    keys, transport, _ = _fetch(
        source, [ok(FORECAST_XML), redirect(STORAGE_URL), ok(FORECAST_XML)], tmp_path
    )

    assert len(keys) == 1
    assert [call.url for call in transport.calls] == [source.url, source.url, STORAGE_URL]


def test_a_cwa_source_without_a_key_fails_before_any_request(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 28, tzinfo=UTC))
    transport = FakeTransport(clock, [])

    with pytest.raises(ValueError, match="CWA API key"):
        fetch_source(
            SOURCES["cwa_observation"],
            destination=LocalDirectoryDestination(tmp_path),
            origin=Origin.LOCAL_FETCH,
            code_version="0.4.0",
            transport=transport,
            api_key=None,
            clock=clock,
            sleep=Sleeps(),
        )

    assert transport.calls == []


def test_logs_and_errors_never_carry_the_key_urls_or_response_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = SOURCES["cwa_forecast_f_d0047_089"]
    keyed_url = f"{source.url}?Authorization={API_KEY}"
    secret_body = b"<html><p>SECRET-RESPONSE-CONTENT</html>"
    leaky_download = f"{STORAGE_URL.removesuffix('.xml')}-leak.xml"
    caplog.set_level(logging.DEBUG)

    with pytest.raises(FetchFailedError) as caught:
        _fetch(
            source,
            [
                status(401, secret_body),
                ConnectionRefusedError(f"connection to {keyed_url} refused"),
                redirect(leaky_download),
                ok(secret_body),
                redirect("https://attacker.example.com/steal"),
            ],
            tmp_path,
        )

    rendered = "".join(traceback.format_exception(caught.value))
    texts = [caplog.text, str(caught.value), rendered]
    for forbidden in (
        API_KEY,
        keyed_url,
        leaky_download,
        "attacker.example.com",
        "SECRET-RESPONSE",
    ):
        assert all(forbidden not in text for text in texts), forbidden
    assert "401" in caplog.text
    assert "ConnectionRefusedError" in caplog.text
    metadata = LocalDirectoryDestination(tmp_path).read_metadata(
        _stored(tmp_path)[0].relative_to(tmp_path).as_posix()
    )
    for value in metadata.to_mapping().values():
        assert API_KEY not in value and "leak" not in value and "SECRET" not in value
