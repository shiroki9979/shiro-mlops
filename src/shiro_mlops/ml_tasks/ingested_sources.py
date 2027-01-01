"""Which sources of ``src/shiro_mlops/raw_responses/sources.json`` an operation on a task reads.

Derived from what the task or the model declares, never listed task by task: the target series
is derived from one source, and the weather mode decides the rest. An operation reacts only to
the import state of the sources it reads (ADR-0021 §2.5).
"""

from collections.abc import Iterable, Mapping

from shiro_mlops.contracts.declaration import Declaration
from shiro_mlops.contracts.input_catalog import WeatherInput
from shiro_mlops.ml_tasks.definition import HOURLY_ACTUAL_LOAD_TARGET, TaskDefinition
from shiro_mlops.task_types import get_task_type

SERIES_SOURCES: Mapping[str, tuple[str, ...]] = {
    HOURLY_ACTUAL_LOAD_TARGET: ("taipower_regional_supply_demand",)
}
"""Target series of the input catalog → the sources it is derived from."""

_OBSERVED = ("cwa_observation",)
WEATHER_SOURCES: Mapping[WeatherInput, tuple[str, ...]] = {
    WeatherInput.OBSERVED: _OBSERVED,
    WeatherInput.FORECAST: (*_OBSERVED, "cwa_forecast_f_d0047_089", "cwa_forecast_f_d0047_091"),
}
"""Weather mode → its sources; forecast weather degrades to observations, so it reads both."""


def sources_of_inputs(series: str, weather: WeatherInput) -> tuple[str, ...]:
    """The sources behind one target series and one weather mode."""
    return (*SERIES_SOURCES[series], *WEATHER_SOURCES[weather])


def sources_of_task(task: TaskDefinition) -> tuple[str, ...]:
    """The sources training, predicting and monitoring the task read.

    Without a ``[training]`` table the task's file does not say which weather its model reads,
    so it counts as forecast weather, which covers both.
    """
    if task.training is None:
        return sources_of_inputs(task.target, WeatherInput.FORECAST)
    task_type = get_task_type(task.training.task_type)
    return sources_of_inputs(task.target, task_type.requirements(task.training.params).weather)


def sources_of_models(declarations: Iterable[Declaration]) -> tuple[str, ...]:
    """The sources behind the inputs the models declare, each once."""
    return tuple(
        dict.fromkeys(
            source_id
            for declaration in declarations
            for source_id in sources_of_inputs(
                declaration.inputs.series.name, declaration.inputs.weather.mode
            )
        )
    )
