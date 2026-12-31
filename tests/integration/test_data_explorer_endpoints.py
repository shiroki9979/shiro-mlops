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
from shiro_mlops.service.data_explorer.series import SeriesField, series_request_params
from tests.helpers import FIXTURE_FETCHED_AT, rfc3339, supply_demand_snapshot


@pytest.fixture(autouse=True)
def _explorer_enabled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "DATA_EXPLORER_ENABLED", True)
    yield


def _documented_parameters(app: FastAPI, path: str) -> dict[str, dict[str, Any]]:
    """Each query parameter OpenAPI lists for `GET path`, by name, with its schema inlined."""
    document = app.openapi()
    components = document.get("components", {}).get("schemas", {})
    return {
        item["name"]: _inlined(item["schema"], components)
        for item in document["paths"][path]["get"].get("parameters", [])
    }


def _inlined(schema: Any, components: dict[str, Any]) -> Any:
    """`schema` with every `$ref` replaced by the component it names."""
    if isinstance(schema, list):
        return [_inlined(item, components) for item in schema]
    if not isinstance(schema, dict):
        return schema
    named = components[schema["$ref"].rsplit("/", 1)[-1]] if "$ref" in schema else {}
    own = {key: _inlined(value, components) for key, value in schema.items() if key != "$ref"}
    return {**named, **own}


def _app_serving(dataset: Dataset, repository: TimeSeriesRepository) -> FastAPI:
    router = APIRouter()
    register_dataset_endpoints(router, [dataset])
    app = FastAPI()
    app.state.repository = repository
    app.include_router(router)
    return app


def test_a_filter_added_to_a_declaration_is_accepted_and_documented_by_its_list(
    test_repo: TimeSeriesRepository,
) -> None:
    """新增篩選只需宣告在資料集定義上，list 端點就接受它，OpenAPI 也列出它。"""
    observed = datetime(2026, 9, 5, 17, 30)
    test_repo.supply_demand_store.upsert(
        supply_demand_snapshot(observed), fetched_at=FIXTURE_FETCHED_AT
    )
    extended = replace(
        NATIONAL_SUPPLY_DEMAND,
        filters=(*NATIONAL_SUPPLY_DEMAND.filters, Exact(name="fore_peak_resv_indicator")),
    )
    app = _app_serving(extended, test_repo)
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


def test_a_filter_and_a_field_added_to_a_declaration_are_served_and_documented_by_its_series(
    test_repo: TimeSeriesRepository,
) -> None:
    """新增篩選與欄位只需宣告在資料集定義上，series 端點就接受它們，OpenAPI 也列出它們。"""
    observed = datetime(2026, 9, 5, 17, 30)
    test_repo.supply_demand_store.upsert(
        supply_demand_snapshot(observed), fetched_at=FIXTURE_FETCHED_AT
    )
    declared = NATIONAL_SUPPLY_DEMAND.series
    assert declared is not None
    new_field = SeriesField(sql="curr_load_wan_kw", unit="萬瓩")
    extended = replace(
        NATIONAL_SUPPLY_DEMAND,
        filters=(*NATIONAL_SUPPLY_DEMAND.filters, Exact(name="fore_peak_resv_indicator")),
        series=replace(declared, fields={**declared.fields, "curr_load_wan_kw": new_field}),
    )
    app = _app_serving(extended, test_repo)
    path = "/data/power/supply-demand/series"
    request = {
        "start": rfc3339(observed),
        "end": rfc3339(observed),
        "fields": "curr_load_wan_kw",
    }

    with TestClient(app) as client:
        kept, dropped = (
            client.get(path, params={**request, "fore_peak_resv_indicator": value})
            for value in ("G", "no-such-indicator")
        )

    assert (kept.status_code, dropped.status_code) == (200, 200)
    assert [(item["field"], item["unit"]) for item in kept.json()["series"]] == [
        ("curr_load_wan_kw", "萬瓩")
    ]
    assert dropped.json()["series"] == []
    documented = _documented_parameters(app, path)
    assert "fore_peak_resv_indicator" in documented
    assert "curr_load_wan_kw" in documented["fields"]["anyOf"][0]["items"]["enum"]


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


SERIES_RULES = {
    "/data/power/load/series": "a machine-readable `suggested_bucket`",
    "/data/power/supply-demand/series": "is the supply margin",
    "/data/power/regional/series": "there is no four-region total",
    "/data/power/units/series": "Members sharing a timestamp are summed first",
    "/data/weather/observations/series": "Stations are never combined",
    "/data/weather/forecasts/series": "the latest release is shown unless a version is named",
    "/data/audits/cwa-observations/series": "each point counts the batches fetched",
    "/data/audits/cwa-forecasts/series": "versions sharing `issued_at` stay separate",
}
"""Each series path with the rule its description must keep telling API readers."""


def test_the_api_serves_the_status_and_a_list_and_series_endpoint_per_dataset() -> None:
    paths = {path for path in create_app().openapi()["paths"] if path.startswith("/data/")}

    assert paths == {"/data/status", *LIST_DESCRIPTIONS, *SERIES_RULES}


def test_each_list_keeps_its_own_description() -> None:
    paths = create_app().openapi()["paths"]

    assert {path: paths[path]["get"]["description"] for path in LIST_DESCRIPTIONS} == (
        LIST_DESCRIPTIONS
    )


@pytest.mark.parametrize(("path", "rule"), SERIES_RULES.items(), ids=list(SERIES_RULES))
def test_each_series_keeps_the_rule_its_description_explains(path: str, rule: str) -> None:
    assert rule in create_app().openapi()["paths"][path]["get"]["description"]


@pytest.mark.parametrize("dataset", DATASETS.values(), ids=lambda dataset: dataset.id)
def test_openapi_lists_exactly_the_parameters_each_list_accepts(dataset: Dataset) -> None:
    documented = _documented_parameters(create_app(), dataset.api_path)

    assert documented.keys() == list_request_params(dataset)


@pytest.mark.parametrize("dataset", DATASETS.values(), ids=lambda dataset: dataset.id)
def test_openapi_lists_exactly_the_parameters_each_series_accepts(dataset: Dataset) -> None:
    documented = _documented_parameters(create_app(), f"{dataset.api_path}/series")

    assert dataset.series is not None
    assert documented.keys() == series_request_params(dataset, dataset.series)


def test_openapi_documents_the_choices_and_defaults_of_the_series_options() -> None:
    documented = _documented_parameters(create_app(), "/data/power/units/series")

    choices = {
        name: (documented[name]["enum"], documented[name]["default"])
        for name in ("group_by", "bucket", "agg")
    }
    assert choices == {
        "group_by": (["unit_type", "none"], "unit_type"),
        "bucket": (["auto", "raw", "1h", "1d"], "auto"),
        "agg": (["avg", "min", "max"], "avg"),
    }
    assert documented["fields"]["anyOf"][0]["items"]["enum"] == ["net_generation_mw", "capacity_mw"]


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
        ("/data/power/regional/series", "region", ["北部", "中部", "南部", "東部"]),
        ("/data/audits/cwa-observations/series", "status", ["complete", "incomplete"]),
        ("/data/audits/cwa-forecasts/series", "status", ["complete", "incomplete"]),
    ],
)
def test_openapi_documents_the_allowed_values_of_fixed_value_filters(
    path: str, parameter: str, values: list[str]
) -> None:
    documented = _documented_parameters(create_app(), path)[parameter]

    assert documented["type"] == "string"
    assert sorted(documented["enum"]) == sorted(values)


@pytest.mark.parametrize("path", ["/data/weather/forecasts", "/data/weather/forecasts/series"])
def test_openapi_documents_all_vintages_as_a_boolean(path: str) -> None:
    documented = _documented_parameters(create_app(), path)

    assert documented["all_vintages"]["type"] == "boolean"
