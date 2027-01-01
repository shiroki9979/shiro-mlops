"""Offline contract tests for canonical CWA ingestion."""

import json
import secrets
from dataclasses import replace
from datetime import datetime

import httpx
import pandas as pd
import pytest
from defusedxml.common import DefusedXmlException
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from shiro_mlops.core.config import Settings
from shiro_mlops.data.cwa_client import (
    DEFAULT_CWA_LOCATIONS,
    CWAClient,
    CWAForecastRelease,
    CWAObservationBatch,
    CWATownshipForecast,
    parse_forecast_release,
    parse_observation_batch,
)
from shiro_mlops.data.repository import TimeSeriesRepository
from tests.observations import FIXTURE_FETCHED_AT
from tests.scenarios.cwa_ingestion_status import (
    COMPLETENESS_CASES,
    assert_python_and_sql_judge_alike,
)

FORECAST_FILE_API_URL = "https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/F-D0047-089"
FORECAST_STORAGE_URL = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/forecast.xml"


def _observation_payload() -> dict:
    return {
        "success": "true",
        "records": {
            "Station": [
                {
                    "StationId": "466920",
                    "StationName": "臺北",
                    "TownCode": "63000050",
                    "ObsTime": {"DateTime": "2026-08-20T14:00:00+08:00"},
                    "WeatherElement": {
                        "AirTemperature": "35.7",
                        "RelativeHumidity": "57",
                        "AirPressure": "1008.2",
                        "Now": {"Precipitation": "T"},
                        "WindSpeed": "3.2",
                        "WindDirection": "990",
                    },
                }
            ]
        },
    }


def _forecast_file_payload() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<cwaopendata>
  <Dataset>
    <DatasetInfo>
      <IssueTime>2026-09-15T05:00:00+08:00</IssueTime>
      <Update>2026-09-15T05:30:00+08:00</Update>
    </DatasetInfo>
    <Locations>
      <Location>
        <LocationName>臺北市</LocationName>
        <Geocode>63000000</Geocode>
        <WeatherElement>
          <ElementName>溫度</ElementName>
          <Time>
            <DataTime>2026-09-15T06:00:00+08:00</DataTime>
            <ElementValue><Temperature>31</Temperature></ElementValue>
          </Time>
        </WeatherElement>
        <WeatherElement>
          <ElementName>相對濕度</ElementName>
          <Time>
            <DataTime>2026-09-15T06:00:00+08:00</DataTime>
            <ElementValue><RelativeHumidity>70</RelativeHumidity></ElementValue>
          </Time>
        </WeatherElement>
      </Location>
    </Locations>
  </Dataset>
</cwaopendata>"""


def _serving_forecast_file(
    content: str = "", location: str = FORECAST_STORAGE_URL
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """Redirect the file API to `location`, and serve `content` from every other URL."""
    requested: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        if request.url.copy_with(query=None) == FORECAST_FILE_API_URL:
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, content=content.encode())

    return httpx.MockTransport(respond), requested


def test_default_cwa_location_catalog_uses_stable_source_ids() -> None:
    assert DEFAULT_CWA_LOCATIONS["Taipei"].station_id == "466920"
    assert DEFAULT_CWA_LOCATIONS["Taipei"].geocode == "63000000"
    assert DEFAULT_CWA_LOCATIONS["Taichung"].station_id == "467490"
    assert DEFAULT_CWA_LOCATIONS["Taichung"].geocode == "66000000"
    assert DEFAULT_CWA_LOCATIONS["Kaohsiung"].station_id == "467441"
    assert DEFAULT_CWA_LOCATIONS["Kaohsiung"].geocode == "64000000"


def test_location_allowlist_can_be_overridden_as_one_mapping() -> None:
    settings = Settings(CWA_LOCATION_ALLOWLIST='{"Metro": {"station_id": "123", "geocode": "456"}}')

    assert settings.cwa_locations["Metro"].station_id == "123"
    assert settings.cwa_locations["Metro"].geocode == "456"


def test_client_fetches_versioned_forecast_from_cwa_file_api() -> None:
    """Forecast versions must come from the source file, not flattened REST data."""
    api_key = secrets.token_urlsafe()
    transport, requested = _serving_forecast_file(_forecast_file_payload())

    release = CWAClient(api_key=api_key, transport=transport).fetch_forecast_release("F-D0047-089")

    assert release.issued_at == pd.Timestamp("2026-09-15 05:00:00")
    assert release.source_updated_at == pd.Timestamp("2026-09-15 05:30:00")
    assert release.forecasts[0].temperature_c == 31.0
    assert release.raw_payload == _forecast_file_payload()
    assert [str(request.url) for request in requested] == [
        f"{FORECAST_FILE_API_URL}?Authorization={api_key}",
        FORECAST_STORAGE_URL,
    ]
    assert "authorization" not in requested[1].headers


def test_client_rejects_unapproved_forecast_file_redirect() -> None:
    """CWA forecast downloads must not redirect credentials to unapproved hosts."""
    transport, requested = _serving_forecast_file(location="https://untrusted.example/forecast.xml")

    with pytest.raises(ValueError, match="not an approved HTTPS target"):
        CWAClient(transport=transport).fetch_forecast_release("F-D0047-089")

    assert [request.url.host for request in requested] == ["opendata.cwa.gov.tw"]


def test_client_does_not_expose_authorization_in_file_request_errors() -> None:
    """Failed file requests must not echo the authorization query value."""
    api_key = secrets.token_hex(8)
    transport = httpx.MockTransport(lambda _: httpx.Response(401))

    with pytest.raises(ValueError, match="got 401") as exc_info:
        CWAClient(api_key=api_key, transport=transport).fetch_forecast_release("F-D0047-089")

    assert api_key not in str(exc_info.value)


@pytest.mark.parametrize("status_code", [401, 429, 503])
def test_client_does_not_expose_authorization_in_observation_request_errors(
    status_code: int,
) -> None:
    """httpx names the full URL, query string included, when it raises for a status."""
    api_key = secrets.token_hex(8)
    transport = httpx.MockTransport(lambda _: httpx.Response(status_code))

    with pytest.raises(ValueError, match=f"got {status_code}") as exc_info:
        CWAClient(api_key=api_key, transport=transport).fetch_observation_batch()

    assert api_key not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_client_parses_a_successful_observation_response() -> None:
    api_key = secrets.token_hex(8)
    requested: list[httpx.URL] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requested.append(request.url)
        return httpx.Response(200, json=_observation_payload(), request=request)

    client = CWAClient(api_key=api_key, transport=httpx.MockTransport(answer))
    batch = client.fetch_observation_batch()

    assert [observation.station_id for observation in batch.observations] == ["466920"]
    assert requested[0].params["Authorization"] == api_key


def test_client_dates_each_response_by_when_it_was_received() -> None:
    """The fetch time (抓取時刻) is taken after the response, the last redirect included."""
    minutes = {"answered": 0}
    forecast_transport, _ = _serving_forecast_file(_forecast_file_payload())

    def answer(request: httpx.Request) -> httpx.Response:
        minutes["answered"] += 1
        if "fileapi" in request.url.path or request.url.host != "opendata.cwa.gov.tw":
            return forecast_transport.handle_request(request)
        return httpx.Response(200, json=_observation_payload())

    client = CWAClient(
        transport=httpx.MockTransport(answer),
        clock=lambda: datetime(2026, 9, 15, 5, 40 + minutes["answered"]),
    )

    batch = client.fetch_observation_batch()
    release = client.fetch_forecast_release("F-D0047-089")

    assert batch.fetched_at == datetime(2026, 9, 15, 5, 41)
    assert release.fetched_at == datetime(2026, 9, 15, 5, 43)


def test_client_rejects_xml_entities_in_forecast_files() -> None:
    """Forecast XML parsing must reject entity declarations from external input."""
    payload = """<!DOCTYPE cwaopendata [<!ENTITY unsafe "unsafe">]>
<cwaopendata>
  <Dataset>
    <DatasetInfo>
      <IssueTime>2026-09-15T05:00:00+08:00</IssueTime>
      <Update>2026-09-15T05:30:00+08:00</Update>
    </DatasetInfo>
    <Locations><Location><Geocode>63000000</Geocode><LocationName>&unsafe;</LocationName></Location></Locations>
  </Dataset>
</cwaopendata>"""
    transport, _ = _serving_forecast_file(payload)

    with pytest.raises(DefusedXmlException):
        CWAClient(transport=transport).fetch_forecast_release("F-D0047-089")


def test_client_rejects_unapproved_forecast_file_api_url() -> None:
    """The CWA membership key must only be sent to the approved API origin."""
    client = CWAClient()
    client.forecast_urls["F-D0047-089"] = "https://untrusted.example/forecast.xml"

    with pytest.raises(ValueError, match="file API URL is not an approved HTTPS target"):
        client.fetch_forecast_release("F-D0047-089")


def test_parse_observation_batch_preserves_raw_and_normalizes_special_values() -> None:
    payload = _observation_payload()

    batch = parse_observation_batch(payload, fetched_at=datetime(2026, 8, 20, 14, 5))

    assert batch.status == "incomplete"
    assert batch.missing_station_ids == ("467441", "467490")
    assert batch.raw_payload == payload
    assert len(batch.observations) == 1
    observation = batch.observations[0]
    assert observation.station_id == "466920"
    assert observation.observed_at == pd.Timestamp("2026-08-20 14:00:00")
    assert observation.temperature_c == 35.7
    assert observation.relative_humidity_pct == 57.0
    assert observation.air_pressure_hpa == 1008.2
    assert observation.precipitation_mm == 0.0
    assert observation.wind_direction_deg is None


@pytest.mark.parametrize("missing", [-99, -99.0, "-99", "-99.0", " -99.00 "])
def test_observation_missing_marker_is_recognised_in_any_numeric_spelling(
    missing: object,
) -> None:
    """The live API sends numbers as JSON floats as well as strings."""
    payload = _observation_payload()
    elements = payload["records"]["Station"][0]["WeatherElement"]
    elements["AirTemperature"] = missing
    elements["RelativeHumidity"] = missing
    elements["Now"] = {"Precipitation": missing}

    observation = parse_observation_batch(payload, fetched_at=FIXTURE_FETCHED_AT).observations[0]

    assert observation.temperature_c is None
    assert observation.relative_humidity_pct is None
    assert observation.precipitation_mm is None


@pytest.mark.parametrize("trace", [-98, -98.0, "-98", "-98.0", "T"])
def test_observation_trace_precipitation_is_zero_in_any_numeric_spelling(
    trace: object,
) -> None:
    payload = _observation_payload()
    payload["records"]["Station"][0]["WeatherElement"]["Now"] = {"Precipitation": trace}

    observation = parse_observation_batch(payload, fetched_at=FIXTURE_FETCHED_AT).observations[0]

    assert observation.precipitation_mm == 0.0


def test_trace_marker_stays_a_plain_number_outside_precipitation() -> None:
    payload = _observation_payload()
    payload["records"]["Station"][0]["WeatherElement"]["AirTemperature"] = -98.0

    observation = parse_observation_batch(payload, fetched_at=FIXTURE_FETCHED_AT).observations[0]

    assert observation.temperature_c == -98.0


@pytest.mark.parametrize(
    ("missing_station_ids", "status"),
    [((), "complete"), (("467490",), "incomplete")],
    ids=["nothing-missing", "station-missing"],
)
def test_observation_batch_completeness_follows_its_missing_station_ids(
    missing_station_ids: tuple[str, ...], status: str
) -> None:
    """觀測批次缺漏測站清單為空即完整，否則不完整。"""
    batch = CWAObservationBatch(
        fetched_at=datetime(2026, 8, 20, 14, 5),
        missing_station_ids=missing_station_ids,
        raw_payload={},
        observations=(),
    )

    assert batch.status == status


@pytest.mark.parametrize(("missing_station_ids", "status"), COMPLETENESS_CASES)
def test_stored_batch_completeness_reads_the_same_in_sql_as_in_python(
    sqlite_engine: Engine, missing_station_ids: tuple[str, ...], status: str
) -> None:
    """Data Explorer 以 SQL 判讀的完整度與擷取端 Python 推導一致。"""
    assert_python_and_sql_judge_alike(sqlite_engine, missing_station_ids, status)


def test_observation_batch_cannot_be_built_with_its_own_completeness() -> None:
    """完整度不是建構參數，app 無法建出與缺漏清單矛盾的批次。"""
    with pytest.raises(TypeError, match="status"):
        CWAObservationBatch(  # type: ignore[call-arg]
            fetched_at=datetime(2026, 8, 20, 14, 5),
            status="complete",
            missing_station_ids=("467490",),
            raw_payload={},
            observations=(),
        )


@pytest.mark.parametrize(
    ("missing_geocodes", "status"),
    [((), "complete"), (("64000000",), "incomplete")],
    ids=["nothing-missing", "geocode-missing"],
)
def test_forecast_release_completeness_follows_its_missing_geocodes(
    missing_geocodes: tuple[str, ...], status: str
) -> None:
    """預報版本缺漏行政區清單為空即完整，否則不完整。"""
    issued_at = pd.Timestamp("2026-08-20 11:00")
    release = CWAForecastRelease(
        dataset_id="F-D0047-089",
        issued_at=issued_at,
        source_updated_at=issued_at,
        fetched_at=issued_at.to_pydatetime(),
        missing_geocodes=missing_geocodes,
        raw_payload={},
        forecasts=(),
    )

    assert release.status == status


def test_forecast_release_cannot_be_built_with_its_own_completeness() -> None:
    """完整度不是建構參數，app 無法建出與缺漏清單矛盾的版本。"""
    issued_at = pd.Timestamp("2026-08-20 11:00")
    with pytest.raises(TypeError, match="status"):
        CWAForecastRelease(  # type: ignore[call-arg]
            dataset_id="F-D0047-089",
            issued_at=issued_at,
            source_updated_at=issued_at,
            fetched_at=issued_at.to_pydatetime(),
            status="complete",
            missing_geocodes=("64000000",),
            raw_payload={},
            forecasts=(),
        )


@pytest.mark.parametrize("value", ["upstream-schema-changed", "NaN", "Infinity"])
def test_observation_parser_rejects_invalid_numbers_with_source_context(value: str) -> None:
    payload = _observation_payload()
    payload["records"]["Station"][0]["WeatherElement"]["AirTemperature"] = value

    with pytest.raises(ValueError, match="466920.*temperature_c"):
        parse_observation_batch(payload, fetched_at=FIXTURE_FETCHED_AT)


def test_forecast_parser_rejects_invalid_numbers_with_source_context() -> None:
    payload = {
        "records": {
            "IssueTime": "2026-08-20T11:00:00+08:00",
            "Update": "2026-08-20T11:20:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "weatherElement": [
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "elementValue": [{"value": "invalid-temperature"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ],
        },
    }

    with pytest.raises(ValueError, match="F-D0047-089.*63000000.*temperature_c"):
        parse_forecast_release(payload, dataset_id="F-D0047-089", fetched_at=FIXTURE_FETCHED_AT)


def test_forecast_parser_treats_hyphen_as_missing_numeric_and_text() -> None:
    """F-D0047-091 emits '-' when a period has no value, including PoP."""
    payload = {
        "records": {
            "IssueTime": "2026-09-29T17:00:00+08:00",
            "Update": "2026-09-29T17:00:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "weatherElement": [
                                {
                                    "elementName": "PoP12h",
                                    "time": [
                                        {
                                            "startTime": "2026-10-03T06:00:00+08:00",
                                            "endTime": "2026-10-03T18:00:00+08:00",
                                            "elementValue": [{"value": "-"}],
                                        }
                                    ],
                                },
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "startTime": "2026-10-03T06:00:00+08:00",
                                            "endTime": "2026-10-03T18:00:00+08:00",
                                            "elementValue": [{"value": "28"}],
                                        }
                                    ],
                                },
                                {
                                    "elementName": "WD",
                                    "time": [
                                        {
                                            "startTime": "2026-10-03T06:00:00+08:00",
                                            "endTime": "2026-10-03T18:00:00+08:00",
                                            "elementValue": [{"value": "-"}],
                                        }
                                    ],
                                },
                            ],
                        }
                    ]
                }
            ],
        }
    }

    release = parse_forecast_release(
        payload, dataset_id="F-D0047-091", fetched_at=FIXTURE_FETCHED_AT
    )
    point = release.forecasts[0]

    assert point.valid_from == pd.Timestamp("2026-10-03 06:00:00")
    assert point.probability_of_precipitation_pct is None
    assert point.temperature_c == 28.0
    assert point.wind_direction is None


def test_repository_persists_canonical_observation_batch(test_repo: TimeSeriesRepository) -> None:
    batch = parse_observation_batch(_observation_payload(), fetched_at=datetime(2026, 8, 20, 14, 5))

    assert test_repo.cwa_weather_store.upsert_cwa_observation_batch(batch).rows == 1

    observations = test_repo.cwa_weather_store.fetch_cwa_station_observations(
        station_id="466920", known_by=None
    )

    assert len(observations) == 1
    assert observations.iloc[0]["station_id"] == "466920"
    assert observations.iloc[0]["temperature_c"] == 35.7
    assert observations.iloc[0]["precipitation_mm"] == 0.0
    assert observations.iloc[0]["wind_direction_deg"] is None


def test_parse_forecast_release_preserves_vintage_and_typed_elements() -> None:
    payload = {
        "records": {
            "IssueTime": "2026-08-20T11:00:00+08:00",
            "Update": "2026-08-20T11:20:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "locationName": "臺北市",
                            "weatherElement": [
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "elementValue": [{"value": "31"}],
                                        }
                                    ],
                                },
                                {
                                    "elementName": "RH",
                                    "time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "elementValue": [{"value": "70"}],
                                        }
                                    ],
                                },
                                {
                                    "elementName": "WD",
                                    "time": [
                                        {
                                            "StartTime": "2026-08-20T12:00:00+08:00",
                                            "EndTime": "2026-08-20T13:00:00+08:00",
                                            "elementValue": [{"value": "偏東風"}],
                                        }
                                    ],
                                },
                            ],
                        }
                    ]
                }
            ],
        }
    }

    release = parse_forecast_release(
        payload, dataset_id="F-D0047-089", fetched_at=FIXTURE_FETCHED_AT
    )

    assert release.issued_at == pd.Timestamp("2026-08-20 11:00:00")
    assert release.source_updated_at == pd.Timestamp("2026-08-20 11:20:00")
    assert release.status == "incomplete"
    assert release.missing_geocodes == ("64000000", "66000000")
    assert release.raw_payload == payload
    point = next(point for point in release.forecasts if point.valid_from.hour == 12)
    assert point.geocode == "63000000"
    assert point.temperature_c == 31.0
    assert point.relative_humidity_pct == 70.0
    assert point.valid_to == point.valid_from


def test_parse_forecast_release_rejects_live_opendata_json_without_source_vintage() -> None:
    """A missing source vintage cannot be replaced with the fetch time."""
    payload = {
        "success": "true",
        "records": {
            "Locations": [
                {
                    "DatasetDescription": "臺灣各縣市鄉鎮未來3天天氣預報",
                    "LocationsName": "台灣",
                    "Dataid": "D0047-089",
                    "Location": [
                        {
                            "LocationName": "臺北市",
                            "Geocode": "63000000",
                            "WeatherElement": [
                                {
                                    "ElementName": "溫度",
                                    "Time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "ElementValue": [{"Temperature": "31"}],
                                        }
                                    ],
                                },
                                {
                                    "ElementName": "相對濕度",
                                    "Time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "ElementValue": [{"RelativeHumidity": "70"}],
                                        }
                                    ],
                                },
                                {
                                    "ElementName": "風向",
                                    "Time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "ElementValue": [{"WindDirection": "偏東風"}],
                                        }
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ]
        },
    }

    with pytest.raises(ValueError, match="missing or invalid IssueTime/Update"):
        parse_forecast_release(
            payload,
            dataset_id="F-D0047-089",
            fetched_at=datetime(2026, 8, 20, 11, 40),
        )


def test_parse_forecast_release_rejects_invalid_source_vintage() -> None:
    """Reject a source vintage that is present but cannot be parsed."""
    payload = {
        "records": {
            "IssueTime": "not-a-timestamp",
            "Update": "also-not-a-timestamp",
            "locations": [],
        }
    }

    with pytest.raises(ValueError, match="missing or invalid IssueTime/Update"):
        parse_forecast_release(payload, dataset_id="F-D0047-089", fetched_at=FIXTURE_FETCHED_AT)


def test_parse_forecast_release_reads_dataset_info_vintage() -> None:
    payload = {
        "records": {
            "datasetInfo": {
                "issueTime": "2026-08-20T11:00:00+08:00",
                "update": "2026-08-20T11:20:00+08:00",
            },
            "Locations": [],
        }
    }

    release = parse_forecast_release(
        payload,
        dataset_id="F-D0047-089",
        fetched_at=datetime(2026, 8, 20, 11, 40),
    )

    assert release.issued_at == pd.Timestamp("2026-08-20 11:00:00")
    assert release.source_updated_at == pd.Timestamp("2026-08-20 11:20:00")


def test_parse_forecast_release_uses_interval_boundaries() -> None:
    payload = {
        "records": {
            "IssueTime": "2026-08-20T11:00:00+08:00",
            "Update": "2026-08-20T11:00:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "weatherElement": [
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "startTime": "2026-08-20T12:00:00+08:00",
                                            "endTime": "2026-08-20T15:00:00+08:00",
                                            "elementValue": [{"value": "30"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ],
        }
    }

    release = parse_forecast_release(
        payload, dataset_id="F-D0047-091", fetched_at=FIXTURE_FETCHED_AT
    )
    point = release.forecasts[0]

    assert point.valid_from == pd.Timestamp("2026-08-20 12:00:00")
    assert point.valid_to == pd.Timestamp("2026-08-20 15:00:00")


def test_parse_forecast_release_marks_a_geocode_missing_when_all_its_times_are_invalid() -> None:
    """A present location without usable child rows must remain retryable as incomplete."""
    payload = {
        "records": {
            "IssueTime": "2026-08-20T11:00:00+08:00",
            "Update": "2026-08-20T11:00:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "weatherElement": [
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "DataTime": "not-a-time",
                                            "elementValue": [{"value": "30"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ],
        }
    }

    release = parse_forecast_release(
        payload, dataset_id="F-D0047-089", fetched_at=FIXTURE_FETCHED_AT
    )

    assert "63000000" in release.missing_geocodes


def test_repository_persists_forecast_vintages_without_overwriting(
    test_repo: TimeSeriesRepository,
) -> None:
    payload = {
        "records": {
            "IssueTime": "2026-08-20T11:00:00+08:00",
            "Update": "2026-08-20T11:20:00+08:00",
            "locations": [
                {
                    "location": [
                        {
                            "geocode": "63000000",
                            "weatherElement": [
                                {
                                    "elementName": "T",
                                    "time": [
                                        {
                                            "DataTime": "2026-08-20T12:00:00+08:00",
                                            "elementValue": [{"value": "31"}],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            ],
        }
    }
    first = parse_forecast_release(payload, dataset_id="F-D0047-089", fetched_at=FIXTURE_FETCHED_AT)
    corrected = parse_forecast_release(
        {**payload, "records": {**payload["records"], "Update": "2026-08-20T11:25:00+08:00"}},
        dataset_id="F-D0047-089",
        fetched_at=FIXTURE_FETCHED_AT,
    )

    assert test_repo.cwa_weather_store.upsert_cwa_forecast_releases([first]).rows == 1
    assert test_repo.cwa_weather_store.upsert_cwa_forecast_releases([corrected]).rows == 1
    rows = test_repo.cwa_weather_store.fetch_cwa_forecast_rows(geocode="63000000", known_by=None)

    assert len(rows) == 2
    assert set(rows["source_updated_at"].dt.hour) == {11}
    assert len(set(rows["source_updated_at"])) == 2


def test_forecast_product_write_failure_rolls_back_entire_batch(
    test_repo: TimeSeriesRepository,
) -> None:
    issued_at = pd.Timestamp("2026-08-20 11:00")
    first = CWAForecastRelease(
        dataset_id="F-D0047-089",
        issued_at=issued_at,
        source_updated_at=issued_at,
        fetched_at=issued_at.to_pydatetime(),
        missing_geocodes=(),
        raw_payload={},
        forecasts=(),
    )
    invalid_second = replace(first, dataset_id=None)

    with pytest.raises(IntegrityError):
        test_repo.cwa_weather_store.upsert_cwa_forecast_releases([first, invalid_second])

    headers = pd.read_sql_query("SELECT * FROM raw_cwa_forecast_release", test_repo.engine)
    assert headers.empty


def test_repository_json_encodes_xml_forecast_raw_payload(
    test_repo: TimeSeriesRepository,
) -> None:
    """Forecast release headers must store XML source files as JSON strings."""
    source_xml = "<cwaopendata><Dataset /></cwaopendata>"
    release = parse_forecast_release(
        {
            "records": {
                "IssueTime": "2026-08-20T11:00:00+08:00",
                "Update": "2026-08-20T11:20:00+08:00",
                "Locations": [],
            }
        },
        dataset_id="F-D0047-089",
        raw_payload=source_xml,
        fetched_at=FIXTURE_FETCHED_AT,
    )

    assert test_repo.cwa_weather_store.upsert_cwa_forecast_releases([release]).rows == 0
    stored = pd.read_sql_query("SELECT raw_payload FROM raw_cwa_forecast_release", test_repo.engine)

    assert json.loads(stored.iloc[0]["raw_payload"]) == source_xml


def test_forecast_query_uses_previous_complete_release_when_latest_lacks_requested_geocode(
    test_repo: TimeSeriesRepository,
) -> None:
    """Newer incomplete releases without Taipei must not hide the prior vintage holding it."""

    def release(
        issued_at: str,
        missing_geocodes: tuple[str, ...],
        geocode: str,
        temperature: float,
    ) -> CWAForecastRelease:
        timestamp = pd.Timestamp(issued_at)
        return CWAForecastRelease(
            dataset_id="F-D0047-089",
            issued_at=timestamp,
            source_updated_at=timestamp,
            fetched_at=timestamp.to_pydatetime(),
            missing_geocodes=missing_geocodes,
            raw_payload={},
            forecasts=(
                CWATownshipForecast(
                    valid_from=pd.Timestamp("2026-08-20 14:00"),
                    valid_to=pd.Timestamp("2026-08-20 14:00"),
                    geocode=geocode,
                    location_name=None,
                    temperature_c=temperature,
                    dew_point_c=None,
                    apparent_temperature_c=None,
                    relative_humidity_pct=70.0,
                    probability_of_precipitation_pct=None,
                    wind_speed_m_s=None,
                    wind_direction=None,
                ),
            ),
        )

    test_repo.cwa_weather_store.upsert_cwa_forecast_releases(
        [release("2026-08-20 10:00", (), "63000050", 30.0)]
    )
    test_repo.cwa_weather_store.upsert_cwa_forecast_releases(
        [release("2026-08-20 11:00", ("63000050",), "64000040", 31.0)]
    )
    test_repo.cwa_weather_store.upsert_cwa_forecast_releases(
        [release("2026-08-20 12:00", ("63000050",), "64000040", 32.0)]
    )

    rows = test_repo.cwa_weather_store.fetch_cwa_forecast_rows(
        geocode="63000050",
        issued_before="2026-08-20 12:00",
        source_updated_before="2026-08-20 12:00",
        known_by=None,
    )

    assert list(rows["temperature_c"]) == [30.0]


@pytest.mark.parametrize("unreadable", ["NaT", float("nan"), "yesterday"])
def test_a_station_with_an_unreadable_time_is_missing_not_stored_without_one(
    unreadable: object,
) -> None:
    payload = _observation_payload()
    payload["records"]["Station"][0]["ObsTime"] = {"DateTime": unreadable}

    batch = parse_observation_batch(payload, fetched_at=FIXTURE_FETCHED_AT)

    assert batch.observations == ()
    assert "466920" in batch.missing_station_ids
