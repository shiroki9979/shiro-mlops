"""``GET /data/status`` reports each source's import state and how the last import ended, from the
database alone."""

from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.raw_import.status import AttemptOutcome, LastImport, keep_last_import
from shiro_mlops.service.api import create_app
from tests.helpers import forecast_release
from tests.import_states import (
    EVERY_STATE,
    FAILED_AT,
    FAILING_IMPORTS,
    SECRETS,
    import_every_source,
    record_states,
)


@pytest.fixture
def client(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setattr(settings, "DATA_EXPLORER_ENABLED", True)
    with TestClient(create_app(repository=test_repo)) as client:
        yield client


@pytest.mark.usefixtures("s3_import_mode")
def test_every_state_is_told_apart_source_by_source(
    client: TestClient, test_repo: TimeSeriesRepository
) -> None:
    record_states(test_repo.engine, EVERY_STATE)

    response = client.get("/data/status")

    assert response.status_code == 200
    assert response.json()["imports"] == [
        {
            "source_id": "taipower_supply_demand",
            "state": "never_imported",
            "last_verified_at": None,
            "last_error_kind": None,
            "last_error_at": None,
            "unparseable_count": 0,
        },
        {
            "source_id": "taipower_regional_supply_demand",
            "state": "verified",
            "last_verified_at": "2026-12-20T09:05:00+08:00",
            "last_error_kind": None,
            "last_error_at": None,
            "unparseable_count": 2,
        },
        {
            "source_id": "taipower_unit_generation",
            "state": "verified",
            "last_verified_at": "2026-12-20T09:05:00+08:00",
            "last_error_kind": "read_failed",
            "last_error_at": "2026-12-20T08:05:00+08:00",
            "unparseable_count": 0,
        },
        {
            "source_id": "cwa_observation",
            "state": "unreachable",
            "last_verified_at": "2026-12-20T09:05:00+08:00",
            "last_error_kind": "listing_failed",
            "last_error_at": "2026-12-20T10:05:00+08:00",
            "unparseable_count": 0,
        },
        {
            "source_id": "cwa_forecast_f_d0047_089",
            "state": "inconsistent",
            "last_verified_at": "2026-12-20T09:05:00+08:00",
            "last_error_kind": "object_changed",
            "last_error_at": "2026-12-20T10:05:00+08:00",
            "unparseable_count": 0,
        },
        {
            "source_id": "cwa_forecast_f_d0047_091",
            "state": "unreachable",
            "last_verified_at": None,
            "last_error_kind": "read_failed",
            "last_error_at": "2026-12-20T10:05:00+08:00",
            "unparseable_count": 0,
        },
    ]


def test_a_stack_that_does_not_import_has_no_states_even_if_rows_remain(
    client: TestClient, test_repo: TimeSeriesRepository
) -> None:
    record_states(test_repo.engine, EVERY_STATE)
    keep_last_import(
        test_repo.engine, LastImport(AttemptOutcome.FAILED, FAILED_AT, "why it failed")
    )

    status = client.get("/data/status").json()
    assert (status["imports"], status["last_import"]) == (None, None)


@pytest.mark.usefixtures("s3_import_mode")
def test_an_enabled_stack_that_never_imported_lists_every_source(client: TestClient) -> None:
    status = client.get("/data/status").json()

    assert len(status["imports"]) == 6
    assert {source["state"] for source in status["imports"]} == {"never_imported"}
    assert status["last_import"] is None


@pytest.mark.usefixtures("s3_import_mode")
@pytest.mark.parametrize("how", FAILING_IMPORTS)
def test_a_failed_import_is_told_until_one_completes_though_every_source_reads_verified(
    how: str, client: TestClient, test_repo: TimeSeriesRepository
) -> None:
    fail, reason = FAILING_IMPORTS[how]
    import_every_source(test_repo.engine, datetime(2026, 12, 20, 9, 5))

    fail(test_repo.engine, datetime(2026, 12, 20, 10, 5))
    response = client.get("/data/status")

    failed = response.json()
    error = failed["last_import"].pop("error")
    assert failed["last_import"] == {
        "outcome": "failed",
        "ended_at": "2026-12-20T10:05:00+08:00",
    }
    assert reason in error
    assert len(failed["imports"]) == 6
    assert {source["state"] for source in failed["imports"]} == {"verified"}
    assert not [secret for secret in SECRETS if secret in response.text]

    import_every_source(test_repo.engine, datetime(2026, 12, 20, 11, 5))

    assert client.get("/data/status").json()["last_import"] == {
        "outcome": "completed",
        "ended_at": "2026-12-20T11:05:00+08:00",
        "error": None,
    }


def test_a_healthy_dataset_stays_healthy_whatever_the_import_states(
    client: TestClient, test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    released_at = datetime(2026, 12, 20, 6)
    monkeypatch.setattr(
        "shiro_mlops.service.data_explorer.dataset_query.now_taiwan",
        lambda: released_at + timedelta(hours=3),
    )
    test_repo.cwa_weather_store.upsert_cwa_forecast_releases([forecast_release(released_at, ())])
    before = client.get("/data/status").json()["datasets"]

    record_states(test_repo.engine, EVERY_STATE)
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")

    after = client.get("/data/status").json()["datasets"]
    assert after == before
    assert next(item for item in after if item["id"] == "cwa_forecasts")["overall"] == "healthy"
