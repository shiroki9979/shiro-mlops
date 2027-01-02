"""Issuing where this stack imports: the import first, then a forecast on what is committed (#594)."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from dagster import Definitions, build_schedule_context
from sqlalchemy import text

from shiro_mlops.data.issued_forecast import IssuedForecast
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from shiro_mlops.ml_tasks.model_store import SavedModel
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.helpers import (
    canonical_observation_batch,
    hourly_load_with_weather,
    issued_forecast_definitions,
    model_host_on,
    runs_start_at,
    scheduler_launch_tags,
    train_and_install_forecast_model,
    write_derived_load,
)
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    OBSERVATIONS,
    REGIONS,
    SUPPLY_DEMAND,
    UNITS,
    one_object_of_every_source,
    raw_object,
)
from tests.run_start_imports import NOT_VERIFIED, ImportingStack, states

LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
ISSUED_AT = datetime(2026, 11, 20, 10, 15)
TICK = ISSUED_AT.replace(tzinfo=ZoneInfo("Asia/Taipei"))
HOURS = 24 * 28
FETCHED = datetime(2026, 11, 20, 2, 10, 5, tzinfo=UTC)
"""10:10:05 in Taiwan, five minutes before the issue."""
HISTORY_FETCHED = datetime(2026, 11, 20, 10, 9, 5)
LATEST = datetime(2026, 11, 20, 10, 10, 5)
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
ISSUED_FORECAST_ASSET = NAMES.issued_forecast
ISSUED_FORECAST_JOB = NAMES.issued_forecast_job
issued_forecast, issued_forecast_job, issued_forecast_schedule = issued_forecast_definitions()


@pytest.fixture
def repo(test_repo: TimeSeriesRepository, isolated_models_dir: Path) -> TimeSeriesRepository:
    """Derived load and a model that serves, but no weather: it can only come from the import."""
    load, weather = hourly_load_with_weather(HOURS, LOAD_ANCHOR)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    _train(test_repo)
    with test_repo.engine.begin() as connection:
        for table in ("raw_cwa_observation_batch", "raw_cwa_station_observation"):
            connection.execute(text(f"DELETE FROM {table}"))
    return test_repo


def _train(repo: TimeSeriesRepository) -> SavedModel:
    return train_and_install_forecast_model(
        repo,
        model_host_on(repo.engine),
        as_of=ISSUED_AT,
        min_training_hours=HOURS,
        n_estimators=20,
    )


def _weather_history() -> RawResponseObject:
    """One response with 20 days of hourly observations up to 10:00, enough for the horizon."""
    stations = [
        {
            "StationId": "466920",
            "StationName": "臺北",
            "ObsTime": {"DateTime": (TICK.replace(minute=0) - timedelta(hours=age)).isoformat()},
            "WeatherElement": {"AirTemperature": "24.0", "RelativeHumidity": "70"},
        }
        for age in range(24 * 20)
    ]
    document = {"records": {"Station": stations}}
    return raw_object(OBSERVATIONS, FETCHED - timedelta(minutes=1), json.dumps(document).encode())


def _issue(repo: TimeSeriesRepository, instance: Any) -> Any:
    """Run the job as the daemon would, four seconds after the tick."""
    execution = issued_forecast_schedule.evaluate_tick(
        build_schedule_context(
            instance=instance, scheduled_execution_time=TICK, resources={"time_series_repo": repo}
        )
    )
    assert execution.run_requests is not None
    [request] = execution.run_requests
    job = Definitions(
        assets=[issued_forecast], jobs=[issued_forecast_job], resources={"time_series_repo": repo}
    ).resolve_job_def(ISSUED_FORECAST_JOB)
    with pytest.MonkeyPatch.context() as patch:
        runs_start_at(patch, instance, TICK + timedelta(seconds=4))
        return job.execute_in_process(
            instance=instance, tags=scheduler_launch_tags(request), raise_on_error=False
        )


def _metadata(result: Any) -> dict[str, Any]:
    [materialization] = result.asset_materializations_for_node(ISSUED_FORECAST_ASSET)
    return {key: value.value for key, value in materialization.metadata.items()}


def _issued(repo: TimeSeriesRepository) -> IssuedForecast:
    issued = repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT)
    assert issued is not None
    return issued


def _recorded(forecast: IssuedForecast) -> dict[str, tuple[str, datetime | None]]:
    assert forecast.import_state is not None
    return {
        source.source_id: (source.state, source.watermark)
        for source in forecast.import_state.sources
    }


def _outcome(forecast: IssuedForecast) -> str:
    """How the issue's own import ended, whatever states earlier imports left."""
    assert forecast.import_state is not None
    return forecast.import_state.outcome


def test_the_forecast_reads_what_its_own_run_imported_and_records_how_far_it_came(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    importing.objects.add(_weather_history())

    result = _issue(repo, dagster_instance)

    assert result.success
    issued = _issued(repo)
    assert (issued.issued_at, issued.load_anchor) == (ISSUED_AT, LOAD_ANCHOR)
    assert issued.status == "degraded"
    assert _recorded(issued) == {
        SUPPLY_DEMAND: ("verified", None),
        REGIONS: ("verified", None),
        UNITS: ("verified", None),
        OBSERVATIONS: ("verified", HISTORY_FETCHED),
        FORECAST_089: ("verified", None),
        FORECAST_091: ("verified", None),
    }
    assert _outcome(issued) == "completed"
    metadata = _metadata(result)
    assert metadata["raw_import_result"] == "verified"
    assert metadata["raw_import_attempt_count"] == 1
    assert set(states(metadata).values()) == {"verified"}


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_an_unverified_source_is_recorded_and_the_forecast_goes_on(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack, how: str
) -> None:
    importing.objects.add(_weather_history(), *one_object_of_every_source(FETCHED))
    importing.fail(repo.engine, REGIONS, how)

    result = _issue(repo, dagster_instance)

    assert result.success
    assert _issued(repo).status == "degraded"
    recorded = {source: state for source, (state, _) in _recorded(_issued(repo)).items()}
    assert recorded.pop(REGIONS) == how
    assert set(recorded.values()) == {"verified"}
    metadata = _metadata(result)
    assert states(metadata)[REGIONS] == how
    assert metadata["raw_import_result"].startswith(f"{REGIONS}: {how} (")
    assert importing.waiting.waits == ([10, 20, 40] if how == "unreachable" else [])


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_a_source_the_forecast_does_not_read_is_recorded_but_not_waited_for(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack, how: str
) -> None:
    importing.objects.add(_weather_history(), *one_object_of_every_source(FETCHED))
    importing.fail(repo.engine, UNITS, how)

    result = _issue(repo, dagster_instance)

    assert result.success
    assert importing.waiting.waits == []
    assert _recorded(_issued(repo))[UNITS][0] == how
    assert _metadata(result)["raw_import_result"] == "verified"


def test_the_time_limit_leaves_what_was_committed_by_then_to_the_forecast(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    """The import reaches the five minutes while it reads the first forecast object."""
    importing.objects.add(_weather_history(), *one_object_of_every_source(FETCHED))

    def slow_forecasts(listed: Any) -> None:
        if FORECAST_089 in listed.key:
            importing.waiting.seconds += 300

    importing.objects.before_read = slow_forecasts

    result = _issue(repo, dagster_instance)

    assert result.success
    assert _issued(repo).status == "degraded"
    recorded = _recorded(_issued(repo))
    assert recorded[OBSERVATIONS] == ("verified", LATEST)
    assert recorded[FORECAST_091] == ("inconsistent", None)
    assert importing.waiting.waits == []
    assert _metadata(result)["issued_at"] == ISSUED_AT.isoformat()


def test_a_lock_held_for_five_minutes_leaves_the_forecast_what_earlier_imports_committed(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    importing.objects.add(_weather_history())
    _an_earlier_import(repo, importing)
    waiting = importing.waiting
    with import_lock(repo.engine, Deadline.starting_now(None, waiting.monotonic), waiting.sleep):
        result = _issue(repo, dagster_instance)

    assert result.success
    assert waiting.seconds == 300
    assert _recorded(_issued(repo))[OBSERVATIONS] == ("verified", HISTORY_FETCHED)
    assert _outcome(_issued(repo)) == "lock_not_acquired"
    metadata = _metadata(result)
    assert "lock_not_acquired" in metadata["raw_import_result"]
    [attempt] = metadata["raw_import_attempts"]
    assert attempt["outcome"] == "lock_not_acquired"


def test_an_import_that_could_not_run_is_told_apart_from_the_states_an_earlier_one_left(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    importing.objects.add(_weather_history())
    _an_earlier_import(repo, importing)
    importing.break_down()

    result = _issue(repo, dagster_instance)

    assert result.success
    issued = _issued(repo)
    assert {state for state, _ in _recorded(issued).values()} == {"verified"}
    assert _outcome(issued) == "failed"


def _an_earlier_import(repo: TimeSeriesRepository, importing: ImportingStack) -> None:
    importing(repo.engine, reads=[OBSERVATIONS], full_comparison_day=None)


def test_an_issue_never_asks_for_a_full_comparison(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    importing.objects.add(_weather_history())
    _an_earlier_import(repo, importing)
    with repo.engine.begin() as connection:
        connection.execute(
            text("UPDATE raw_import_status SET last_full_comparison_at = '2026-01-01 00:00:00'")
        )

    _issue(repo, dagster_instance)

    assert importing.calls[-1]["full_comparison_day"] is None
    assert importing.calls[-1]["time_limit"] == timedelta(minutes=5)
    [listed_after] = [after for s, after in importing.objects.listings[-6:] if s == OBSERVATIONS]
    assert listed_after is not None


def test_an_issue_time_on_record_is_not_imported_for(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    importing.objects.add(_weather_history())
    _issue(repo, dagster_instance)
    first = _issued(repo)
    importing.calls.clear()

    result = _issue(repo, dagster_instance)

    assert result.success
    assert importing.calls == []
    assert "raw_import_sources" not in _metadata(result)
    assert _issued(repo) == first


def test_an_issue_that_cannot_forecast_fails_with_the_import_states(
    repo: TimeSeriesRepository, dagster_instance: Any, importing: ImportingStack
) -> None:
    """No observation was ever imported, so there is no weather and the forecast is unavailable."""
    importing.fail(repo.engine, OBSERVATIONS, "unreachable")

    result = _issue(repo, dagster_instance)

    assert not result.success
    [event] = [event for event in result.all_events if event.is_step_failure]
    failure = event.step_failure_data.user_failure_data
    assert "No weather coverage" in failure.description
    metadata = {key: value.value for key, value in failure.metadata.items()}
    assert states(metadata)[OBSERVATIONS] == "unreachable"
    assert metadata["raw_import_attempt_count"] == 4
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None
