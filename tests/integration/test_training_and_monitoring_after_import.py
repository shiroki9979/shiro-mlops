"""Training and monitoring where this stack imports: one refuses unverified data, one reports it (#594, #657)."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from dagster import (
    AssetKey,
    AssetsDefinition,
    AssetSelection,
    Definitions,
    define_asset_job,
    in_process_executor,
    materialize,
)
from dagster._core.definitions.job_base import InMemoryJob
from dagster._core.execution.api import create_execution_plan, execute_run

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.io_managers import get_parquet_io_manager
from shiro_mlops.data.gate_verdict_store import GateVerdictStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.monitoring import read_published_report
from shiro_mlops.ml_tasks.servability import check_servability
from shiro_mlops.pipelines import task_pipelines
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.task_pipelines import build_task_pipeline
from shiro_mlops.pipelines.tracking import TrackedRun
from shiro_mlops.raw_import.status import ImportState, read_import_records
from tests.helpers import (
    canonical_observation_batch,
    hourly_load_with_weather,
    model_host_on,
    train_and_install_forecast_model,
    write_derived_load,
)
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    OBSERVATIONS,
    REGIONS,
    SOURCES,
    UNITS,
    one_object_of_every_source,
)
from tests.run_start_imports import NOT_VERIFIED, ImportingStack, states

LOAD_PATTERN_ANOMALY = "load_pattern_anomaly"
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
HOURS = 24 * 28


@pytest.fixture
def importing(importing: ImportingStack) -> ImportingStack:
    importing.objects.add(*one_object_of_every_source())
    return importing


@pytest.fixture
def last_hour() -> datetime:
    """The load reaches the present, so a manual run has a window to score."""
    return datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)


@pytest.fixture
def repo(
    test_repo: TimeSeriesRepository, isolated_models_dir: Path, min_hours: int, last_hour: datetime
) -> TimeSeriesRepository:
    load, weather = hourly_load_with_weather(HOURS, last_hour)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return test_repo


def _assets(task_id: str) -> dict[str, AssetsDefinition]:
    """Training and monitoring assets; issuing refuses a run that has no schedule tick."""
    pipeline = build_task_pipeline(deployed_tasks(), task_id)
    issued = TaskPipelineNames(task_id).issued_forecast
    return {
        asset.key.to_user_string(): asset
        for asset in pipeline.assets
        if asset.key.to_user_string() != issued
    }


def _materialize(repo: TimeSeriesRepository, instance: Any, tmp_path: Path, *assets: Any) -> Any:
    tracked = TrackedRun(run_id="run-1", model_version="1")
    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=tracked):
        return materialize(
            assets,
            resources={
                "time_series_repo": repo,
                "io_manager": get_parquet_io_manager(data_dir=tmp_path),
            },
            instance=instance,
            raise_on_error=False,
        )


PARTS = ("selected", "resumed")
"""The two ways to execute a part of the training job: select its assets, or redo steps of a run."""


def _training_job(repo: TimeSeriesRepository, tmp_path: Path) -> Any:
    return Definitions(
        assets=list(_assets(DYNAMIC_HORIZON_FORECAST).values()),
        jobs=[
            define_asset_job(
                NAMES.training_job, selection=AssetSelection.assets(NAMES.features).downstream()
            )
        ],
        resources={
            "time_series_repo": repo,
            "io_manager": get_parquet_io_manager(data_dir=tmp_path),
        },
        executor=in_process_executor,
    ).resolve_job_def(NAMES.training_job)


def _execute_part(
    repo: TimeSeriesRepository, instance: Any, tmp_path: Path, part: str, *names: str
) -> Any:
    """Execute only ``names`` of the training job, over the table an earlier run's features left."""
    job = _training_job(repo, tmp_path)
    tracked = TrackedRun(run_id="run-1", model_version="1")
    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=tracked):
        if part == "selected":
            return job.execute_in_process(
                instance=instance,
                asset_selection=[AssetKey(name) for name in names],
                raise_on_error=False,
            )
        plan = create_execution_plan(job, step_keys_to_execute=list(names))
        run = instance.create_run_for_job(job, execution_plan=plan)
        return execute_run(InMemoryJob(job), run, instance)


def _metadata(result: Any, node: str) -> dict[str, Any]:
    [materialization] = result.asset_materializations_for_node(node)
    return {key: value.value for key, value in materialization.metadata.items()}


def _failure(result: Any) -> tuple[str, dict[str, Any]]:
    [event] = [event for event in result.all_events if event.is_step_failure]
    failure = event.step_failure_data.user_failure_data
    return failure.description, {key: value.value for key, value in failure.metadata.items()}


def _features(repo: TimeSeriesRepository, instance: Any, tmp_path: Path, task_id: str) -> Any:
    features = _assets(task_id)[TaskPipelineNames(task_id).features]
    return _materialize(repo, instance, tmp_path, features)


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_training_fails_before_it_reads_data_a_source_may_be_missing_from(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    how: str,
) -> None:
    importing.fail(repo.engine, OBSERVATIONS, how)

    result = _features(repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST)

    description, metadata = _failure(result)
    assert f"{OBSERVATIONS}: {how} (" in description
    assert REGIONS not in description
    assert states(metadata)[OBSERVATIONS] == how
    assert metadata["raw_import_attempt_count"] == (4 if how == "unreachable" else 1)
    assert result.asset_materializations_for_node(NAMES.features) == []
    assert not list(tmp_path.glob("*features*"))


def test_training_goes_on_once_a_retry_reaches_the_source(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    importing.fail(repo.engine, OBSERVATIONS, "unreachable")
    importing.waiting.then = lambda count: importing.objects.failing_listings.clear()

    result = _features(repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST)

    assert result.success
    metadata = _metadata(result, NAMES.features)
    assert metadata["raw_import_result"] == "verified"
    assert metadata["raw_import_attempt_count"] == 2
    assert metadata["rows"] == HOURS


@pytest.mark.parametrize(
    ("task_id", "source_ids"),
    [
        (LOAD_PATTERN_ANOMALY, (FORECAST_089, FORECAST_091)),
        (DYNAMIC_HORIZON_FORECAST, (UNITS,)),
    ],
)
@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_training_ignores_sources_its_task_does_not_read(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    task_id: str,
    source_ids: tuple[str, ...],
    how: str,
) -> None:
    for source_id in source_ids:
        importing.fail(repo.engine, source_id, how)

    result = _features(repo, dagster_instance, tmp_path, task_id)

    assert result.success
    assert importing.waiting.waits == []
    assert states(_metadata(result, TaskPipelineNames(task_id).features))[source_ids[0]] == how


def test_training_goes_on_when_a_source_it_does_not_read_cannot_be_written(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    importing.refuse(monkeypatch, UNITS)

    result = _features(repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST)

    assert result.success
    metadata = _metadata(result, NAMES.features)
    assert metadata["raw_import_result"] == "verified"
    assert states(metadata) == {**dict.fromkeys(SOURCES, "verified"), UNITS: "inconsistent"}


def test_training_asks_for_the_full_comparison_of_its_day(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    before = taiwan_now().date()

    _features(repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST)

    [call] = importing.calls
    assert call["full_comparison_day"] in {before, taiwan_now().date()}


def test_a_training_run_that_waits_for_more_data_still_says_what_was_imported(
    test_repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
) -> None:
    result = _features(test_repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST)

    _, metadata = _failure(result)
    assert metadata["valid_hours"] == 0
    assert set(states(metadata).values()) == {"verified"}


def test_a_training_run_imports_once_and_its_monitoring_lists_the_states_it_left(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    result = _materialize(
        repo, dagster_instance, tmp_path, *_assets(DYNAMIC_HORIZON_FORECAST).values()
    )

    assert result.success
    assert len(importing.calls) == 1
    assert not [key for key in _metadata(result, NAMES.model) if key.startswith("raw_import")]
    metadata = _metadata(result, NAMES.monitoring)
    assert set(states(metadata).values()) == {"verified"}
    assert "raw_import_attempt_count" not in metadata
    report = read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST)
    assert report is not None
    assert [source["source_id"] for source in report["import_status"]] == list(SOURCES)
    assert report["import_outcome"] is None, "the monitoring itself imported nothing"


def test_monitoring_alone_imports_even_in_a_part_of_the_training_job(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    """Selecting or re-executing only the monitoring of a training run reads ingested data anew."""
    for count, part in enumerate(PARTS, start=1):
        assert _execute_part(repo, dagster_instance, tmp_path, part, NAMES.monitoring).success
        assert len(importing.calls) == count


@pytest.fixture
def training_table(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    """The training table of an earlier run, whose import is not counted."""
    assert _features(repo, dagster_instance, tmp_path, DYNAMIC_HORIZON_FORECAST).success
    importing.calls.clear()


@pytest.mark.usefixtures("training_table")
@pytest.mark.parametrize("part", PARTS)
@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_a_model_without_its_features_is_not_trained_or_judged_on_unverified_data(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    isolated_models_dir: Path,
    how: str,
    part: str,
) -> None:
    importing.fail(repo.engine, OBSERVATIONS, how)
    stored = sorted(isolated_models_dir.rglob("*"))

    result = _execute_part(repo, dagster_instance, tmp_path, part, NAMES.model, NAMES.monitoring)

    description, metadata = _failure(result)
    assert f"{OBSERVATIONS}: {how} (" in description
    assert REGIONS not in description
    assert states(metadata)[OBSERVATIONS] == how
    assert metadata["raw_import_attempt_count"] == (4 if how == "unreachable" else 1)
    assert result.asset_materializations_for_node(NAMES.model) == []
    assert ServabilityReportStore(repo.engine).history(DYNAMIC_HORIZON_FORECAST) == ()
    assert GateVerdictStore(repo.engine).history(DYNAMIC_HORIZON_FORECAST) == ()
    assert sorted(isolated_models_dir.rglob("*")) == stored


@pytest.mark.usefixtures("training_table")
@pytest.mark.parametrize("part", PARTS)
def test_a_model_without_its_features_imports_once_before_it_trains(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    monkeypatch: pytest.MonkeyPatch,
    part: str,
) -> None:
    """A source the task does not read is left unverified and changes nothing."""
    importing.fail(repo.engine, UNITS, "unreachable")
    fit = task_pipelines.fit_task
    imports_before_fit: list[int] = []

    def counting_fit(*args: Any) -> Any:
        imports_before_fit.append(len(importing.calls))
        return fit(*args)

    monkeypatch.setattr(task_pipelines, "fit_task", counting_fit)
    before = taiwan_now().date()

    result = _execute_part(repo, dagster_instance, tmp_path, part, NAMES.model, NAMES.monitoring)

    assert result.success
    assert imports_before_fit == [1]
    [call] = importing.calls
    assert call["full_comparison_day"] in {before, taiwan_now().date()}
    expected = {**dict.fromkeys(SOURCES, "verified"), UNITS: "unreachable"}
    metadata = _metadata(result, NAMES.model)
    assert metadata["raw_import_result"] == "verified"
    assert metadata["raw_import_attempt_count"] == 1
    assert states(metadata) == expected
    [verdict] = GateVerdictStore(repo.engine).history(DYNAMIC_HORIZON_FORECAST)
    assert metadata["gate_verdict_id"] == verdict.id
    monitored = _metadata(result, NAMES.monitoring)
    assert states(monitored) == expected
    assert "raw_import_attempt_count" not in monitored
    report = read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST)
    assert report is not None
    assert {s["source_id"]: s["state"] for s in report["import_status"]} == expected
    assert report["import_outcome"] is None, "the monitoring itself imported nothing"


@pytest.mark.usefixtures("training_table")
def test_a_model_that_imported_and_is_not_servable_says_both(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(check_servability.__kwdefaults__, "max_total_bytes", 1)

    result = _execute_part(repo, dagster_instance, tmp_path, "selected", NAMES.model)

    _, metadata = _failure(result)
    assert metadata["servability_rules"]
    assert metadata["raw_import_result"] == "verified"
    assert set(states(metadata).values()) == {"verified"}


def _monitor(repo: TimeSeriesRepository, instance: Any, tmp_path: Path) -> dict[str, Any]:
    result = _materialize(
        repo, instance, tmp_path, _assets(DYNAMIC_HORIZON_FORECAST)[NAMES.monitoring]
    )
    assert result.success
    report = read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST)
    assert report is not None
    return report


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_monitoring_reports_an_unverified_source_without_a_word_in_its_status(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    last_hour: datetime,
    how: str,
) -> None:
    train_and_install_forecast_model(
        repo,
        model_host_on(repo.engine),
        as_of=last_hour + timedelta(hours=1),
        min_training_hours=24,
        n_estimators=20,
    )
    verified = _monitor(repo, dagster_instance, tmp_path)
    importing.fail(repo.engine, REGIONS, how)

    unverified = _monitor(repo, dagster_instance, tmp_path)

    assert (unverified["status"], unverified["warnings"]) == (
        verified["status"],
        verified["warnings"],
    )
    assert unverified["evaluations"] == verified["evaluations"] != []
    listed = {source["source_id"]: source for source in unverified["import_status"]}
    assert {source: entry["state"] for source, entry in listed.items()} == {
        **dict.fromkeys(SOURCES, "verified"),
        REGIONS: how,
    }
    assert listed[REGIONS]["last_error_kind"] == (
        "listing_failed" if how == "unreachable" else "object_changed"
    )
    assert listed[REGIONS]["last_verified_at"] is not None
    assert {entry["unparseable_count"] for entry in listed.values()} == {0}


@pytest.mark.parametrize("how", NOT_VERIFIED)
def test_monitoring_alone_says_what_it_imported_and_waits_for_no_source_it_does_not_read(
    repo: TimeSeriesRepository,
    dagster_instance: Any,
    tmp_path: Path,
    importing: ImportingStack,
    how: str,
) -> None:
    importing.fail(repo.engine, UNITS, how)

    result = _materialize(
        repo, dagster_instance, tmp_path, _assets(DYNAMIC_HORIZON_FORECAST)[NAMES.monitoring]
    )

    assert result.success
    assert importing.waiting.waits == []
    metadata = _metadata(result, NAMES.monitoring)
    assert metadata["raw_import_result"] == "verified"
    assert metadata["raw_import_attempt_count"] == 1
    assert states(metadata) == {**dict.fromkeys(SOURCES, "verified"), UNITS: how}


def test_monitoring_tells_an_import_that_could_not_run_from_the_states_an_earlier_one_left(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    assert _monitor(repo, dagster_instance, tmp_path)["import_outcome"] == "completed"
    importing.break_down()

    report = _monitor(repo, dagster_instance, tmp_path)

    assert report["import_outcome"] == "failed"
    assert {source["state"] for source in report["import_status"]} == {"verified"}


def test_monitoring_where_nothing_is_imported_reports_null(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path
) -> None:
    result = _materialize(
        repo, dagster_instance, tmp_path, _assets(DYNAMIC_HORIZON_FORECAST)[NAMES.monitoring]
    )

    assert "raw_import_sources" not in _metadata(result, NAMES.monitoring)
    report = read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST)
    assert report is not None and report["import_status"] is report["import_outcome"] is None
    assert {r.status for r in read_import_records(repo.engine).values()} == {None}


def test_a_full_comparison_is_asked_for_by_the_day_the_run_is_of(
    repo: TimeSeriesRepository, dagster_instance: Any, tmp_path: Path, importing: ImportingStack
) -> None:
    _monitor(repo, dagster_instance, tmp_path)
    _monitor(repo, dagster_instance, tmp_path)

    [first, second] = [
        [after is None for _, after in importing.objects.listings[start : start + 6]]
        for start in (0, 6)
    ]
    assert first == [True] * 6
    assert second == [False] * 6
    states_now = [r.status for r in read_import_records(repo.engine).values()]
    assert all(s is not None and s.state is ImportState.VERIFIED for s in states_now)
