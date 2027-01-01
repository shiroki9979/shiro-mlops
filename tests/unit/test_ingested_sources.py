"""Which raw-response sources each operation on a task reads (#594's table, ADR-0021 §2.5)."""

from dataclasses import replace

import pytest

from shiro_mlops.contracts.input_catalog import SERIES, WeatherInput
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.ingested_sources import (
    SERIES_SOURCES,
    WEATHER_SOURCES,
    sources_of_models,
    sources_of_task,
)
from shiro_mlops.raw_responses.sources import load_sources
from tests.helpers import golden_model

REGIONS_AND_OBSERVATIONS = ("taipower_regional_supply_demand", "cwa_observation")
WITH_FORECASTS = (
    *REGIONS_AND_OBSERVATIONS,
    "cwa_forecast_f_d0047_089",
    "cwa_forecast_f_d0047_091",
)


@pytest.mark.parametrize(
    ("task_id", "sources"),
    [
        ("dynamic_horizon_forecast", WITH_FORECASTS),
        ("high_load_alert", WITH_FORECASTS),
        ("load_pattern_anomaly", REGIONS_AND_OBSERVATIONS),
    ],
)
def test_a_task_reads_the_sources_its_weather_mode_needs(
    task_id: str, sources: tuple[str, ...]
) -> None:
    assert sources_of_task(deployed_task(task_id)) == sources


def test_a_task_the_platform_does_not_train_counts_as_reading_forecasts() -> None:
    pinned_only = replace(deployed_task("load_pattern_anomaly"), training=None)

    assert sources_of_task(pinned_only) == WITH_FORECASTS


def test_models_are_judged_by_the_weather_they_declare() -> None:
    forecast = golden_model(task_id=DYNAMIC_HORIZON_FORECAST).declaration
    weather = forecast.inputs.weather.model_copy(update={"mode": WeatherInput.OBSERVED})
    observed = forecast.model_copy(
        update={"inputs": forecast.inputs.model_copy(update={"weather": weather})}
    )

    assert sources_of_models([observed]) == REGIONS_AND_OBSERVATIONS
    assert sources_of_models([observed, forecast]) == WITH_FORECASTS


def test_every_target_series_and_weather_mode_names_sources_of_the_source_list() -> None:
    named = {source for sources in SERIES_SOURCES.values() for source in sources}
    named |= {source for sources in WEATHER_SOURCES.values() for source in sources}

    assert SERIES_SOURCES.keys() == SERIES.keys()
    assert WEATHER_SOURCES.keys() == set(WeatherInput)
    assert named <= load_sources().keys()
