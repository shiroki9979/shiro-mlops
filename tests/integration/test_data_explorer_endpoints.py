"""Data Explorer endpoints as registered from the dataset declarations: paths, parameters, OpenAPI."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.service.api import create_app
from shiro_mlops.service.data_explorer.datasets import DATASETS, NATIONAL_SUPPLY_DEMAND, Dataset
from shiro_mlops.service.data_explorer.datasets.definition import Exact
from shiro_mlops.service.data_explorer.query import list_request_params
from shiro_mlops.service.data_explorer.router import register_dataset_endpoints
from tests.helpers import rfc3339, supply_demand_snapshot


@pytest.fixture(autouse=True)
def _explorer_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "DATA_EXPLORER_ENABLED", True)
    yield


def _documented_parameters(app: FastAPI, path: str) -> dict[str, dict[str, Any]]:
    """Each query parameter OpenAPI lists for `GET path`, by name, with its schema."""
    operation = app.openapi()["paths"][path]["get"]
    return {item["name"]: item["schema"] for item in operation.get("parameters", [])}


def test_a_filter_added_to_a_declaration_is_accepted_and_documented_by_its_list(
    test_repo: TimeSeriesRepository,
) -> None:
    """新增篩選只需宣告在資料集定義上，list 端點就接受它，OpenAPI 也列出它。"""
    observed = datetime(2026, 9, 5, 17, 30)
    test_repo.supply_demand_store.upsert(supply_demand_snapshot(observed))
    extended = replace(
        NATIONAL_SUPPLY_DEMAND,
        filters=(*NATIONAL_SUPPLY_DEMAND.filters, Exact(name="fore_peak_resv_indicator")),
    )
    router = APIRouter()
    register_dataset_endpoints(router, [extended])
    app = FastAPI()
    app.state.repository = test_repo
    app.include_router(router)
    window = {"start": rfc3339(observed - timedelta(hours=1)), "end": rfc3339(observed)}

    with TestClient(app) as client:
        kept, dropped = (
            client.get(
                "/data/power/supply-demand", params={**window, "fore_peak_resv_indicator": value}
            )
            for value in ("G", "no-such-indicator")
        )

    assert (kept.status_code, dropped.status_code) == (200, 200)
    assert (len(kept.json()["items"]), len(dropped.json()["items"])) == (1, 0)
    assert "fore_peak_resv_indicator" in _documented_parameters(app, "/data/power/supply-demand")


LIST_DESCRIPTIONS = {
    "/data/power/load": "List persisted hourly electricity load rows.",
    "/data/power/supply-demand": "List persisted national supply-demand snapshots.",
    "/data/power/regional": "List persisted regional supply-demand snapshots.",
    "/data/power/units": "List persisted unit-generation snapshots.",
    "/data/weather/observations": "List persisted CWA station observations.",
    "/data/weather/forecasts": "List persisted CWA township forecast vintages.",
    "/data/audits/cwa-observations": (
        "List CWA observation batch audit headers without raw payloads."
    ),
    "/data/audits/cwa-forecasts": "List CWA forecast release audit headers without raw payloads.",
}


def test_the_api_serves_the_status_and_a_list_and_series_endpoint_per_dataset() -> None:
    paths = {path for path in create_app().openapi()["paths"] if path.startswith("/data/")}

    assert paths == {
        "/data/status",
        *LIST_DESCRIPTIONS,
        *(f"{path}/series" for path in LIST_DESCRIPTIONS),
    }


def test_each_list_keeps_its_own_description() -> None:
    paths = create_app().openapi()["paths"]

    assert {path: paths[path]["get"]["description"] for path in LIST_DESCRIPTIONS} == (
        LIST_DESCRIPTIONS
    )


@pytest.mark.parametrize("dataset", DATASETS.values(), ids=lambda dataset: dataset.id)
def test_openapi_lists_exactly_the_parameters_each_list_accepts(dataset: Dataset) -> None:
    documented = _documented_parameters(create_app(), dataset.api_path)

    assert documented.keys() == list_request_params(dataset)


@pytest.mark.parametrize("path", LIST_DESCRIPTIONS)
def test_openapi_documents_a_refused_list_parameter_as_text(path: str) -> None:
    """The lists never answer with FastAPI's validation error array, so OpenAPI must not say so."""
    refusal = create_app().openapi()["paths"][path]["get"]["responses"]["422"]

    schema = refusal["content"]["application/json"]["schema"]
    assert schema["properties"]["detail"]["type"] == "string"


@pytest.mark.parametrize("path", LIST_DESCRIPTIONS)
def test_openapi_documents_the_page_size_as_an_integer_from_1_to_200(path: str) -> None:
    limit = _documented_parameters(create_app(), path)["limit"]

    assert (limit["type"], limit["minimum"], limit["maximum"]) == ("integer", 1, 200)


@pytest.mark.parametrize(
    ("path", "parameter", "values"),
    [
        ("/data/power/regional", "region", ["北部", "中部", "南部", "東部"]),
        ("/data/power/regional", "completeness", ["complete", "incomplete"]),
        ("/data/audits/cwa-observations", "status", ["complete", "incomplete"]),
        ("/data/audits/cwa-forecasts", "status", ["complete", "incomplete"]),
    ],
)
def test_openapi_documents_the_allowed_values_of_fixed_value_filters(
    path: str, parameter: str, values: list[str]
) -> None:
    documented = _documented_parameters(create_app(), path)[parameter]

    assert documented["type"] == "string"
    assert sorted(documented["enum"]) == sorted(values)


def test_openapi_documents_all_vintages_as_a_boolean_on_the_list() -> None:
    documented = _documented_parameters(create_app(), "/data/weather/forecasts")

    assert documented["all_vintages"]["type"] == "boolean"
