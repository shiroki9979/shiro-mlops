"""Contract tests for generated task schedules: readiness from the task definition's policies."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from dagster import AssetMaterialization, Definitions, build_schedule_context

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.execution_origin import SCHEDULE_NAME_TAG, SCHEDULED_TICK_TAG
from shiro_mlops.pipelines.schedules import CWA_INGESTION_ASSETS, TAIPOWER_REALTIME_SNAPSHOT_ASSETS
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipeline
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.tasks.model_store import ModelStore
from tests.helpers import (
    derived_hourly_load,
    install_model_double,
    selected_asset_names,
    task_jobs,
    write_derived_load,
)

TICK = datetime(2026, 9, 27, 0, 0, tzinfo=ZoneInfo("Asia/Taipei"))
LAST_HOUR = datetime(2026, 9, 26, 23, 0)
# 由區域快照推算的資產；訓練與監控只能讀它寫入的資料表，不能執行它。
DERIVATION_ASSET = "raw_taipower_load"
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)

# 監控排程讀 DATA_DIR 下的模型目錄；隔離後主機上的 data/models 不會影響判定。
pytestmark = pytest.mark.usefixtures("isolated_models_dir")


def _tick(schedule_name: str, repository: TimeSeriesRepository, instance):
    context = build_schedule_context(
        instance=instance,
        scheduled_execution_time=TICK,
        resources={"time_series_repo": repository},
    )
    return _schedule(schedule_name).evaluate_tick(context)


def _schedule(name: str):
    pipeline = build_task_pipeline(deployed_tasks(), DYNAMIC_HORIZON_FORECAST)
    return next(schedule for schedule in pipeline.schedules if schedule.name == name)


@pytest.mark.parametrize("job", task_jobs(), ids=lambda job: job.name)
def test_task_jobs_read_persisted_load_without_snapshots_or_external_apis(job) -> None:
    selected = selected_asset_names(job)

    assert selected.isdisjoint(TAIPOWER_REALTIME_SNAPSHOT_ASSETS)
    assert selected.isdisjoint(CWA_INGESTION_ASSETS)
    assert DERIVATION_ASSET not in selected


def test_training_job_runs_features_model_monitoring_and_feast_export() -> None:
    training_job = next(job for job in task_jobs() if job.name == NAMES.training_job)

    assert selected_asset_names(training_job) == {
        NAMES.features,
        NAMES.model,
        NAMES.monitoring,
        "taipower_features",
        "weather_features",
    }


def test_deployed_definitions_provide_the_store_that_readiness_schedules_query() -> None:
    Definitions.validate_loadable(defs)

    for name in (NAMES.training_schedule, NAMES.monitoring_schedule):
        assert defs.resolve_schedule_def(name).required_resource_keys == {"time_series_repo"}


def test_training_skips_with_accumulation_reason_during_cold_start(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours - 1, LAST_HOUR))

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert "23 valid hourly observations" in execution.skip_message
    assert "24 required" in execution.skip_message


def test_training_triggers_once_accumulation_is_sufficient(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.skip_message is None
    assert [request.run_key for request in execution.run_requests] == ["2026-09-27T00:00:00"]


def test_training_skips_while_the_desired_state_turns_auto_train_off(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``auto_train = false`` is read on every tick, with no restart (ADR-0020 §2.2)."""
    deployed_tasks()
    serving = tmp_path / "repo" / "serving"
    serving.mkdir(parents=True)
    (serving / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text("auto_train = false\n", "utf-8")
    monkeypatch.setattr(settings, "REPO_ROOT", serving.parent)
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))

    off = _tick(NAMES.training_schedule, test_repo, dagster_instance)
    (serving / f"{DYNAMIC_HORIZON_FORECAST}.toml").write_text("auto_train = true\n", "utf-8")
    on = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert off.run_requests == []
    assert "auto_train = false" in off.skip_message
    assert f"manual {NAMES.training_job} run still trains" in off.skip_message
    assert len(on.run_requests) == 1


@pytest.mark.parametrize("schedule_name", [NAMES.training_schedule, NAMES.monitoring_schedule])
def test_task_schedules_tag_the_run_with_their_taiwan_local_tick(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, schedule_name: str
) -> None:
    """The tick reaches features and monitoring as a run tag, never as config an operator could type in."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    dagster_instance.report_runless_asset_event(AssetMaterialization(NAMES.model))

    [request] = _tick(schedule_name, test_repo, dagster_instance).run_requests

    assert request.run_key == "2026-09-27T00:00:00"
    assert request.tags == {
        SCHEDULE_NAME_TAG: schedule_name,
        SCHEDULED_TICK_TAG: "2026-09-27T00:00:00",
    }
    assert not request.run_config


@pytest.mark.parametrize("schedule_name", [NAMES.training_schedule, NAMES.monitoring_schedule])
def test_task_schedules_without_tick_time_request_an_untagged_undeduplicated_run(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, schedule_name: str
) -> None:
    """Manual schedule evaluation has no tick for run-key deduplication and must still succeed."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    dagster_instance.report_runless_asset_event(AssetMaterialization(NAMES.model))
    context = build_schedule_context(
        instance=dagster_instance, resources={"time_series_repo": test_repo}
    )

    [request] = _schedule(schedule_name).evaluate_tick(context).run_requests

    assert request.run_key is None
    assert SCHEDULED_TICK_TAG not in request.tags


def test_monitoring_skips_until_a_model_has_been_trained(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))

    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert NAMES.model in execution.skip_message


def test_monitoring_skips_with_accumulation_reason_during_cold_start(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert "0 valid hourly observations" in execution.skip_message


def test_monitoring_triggers_after_training_materialized_a_model(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    dagster_instance.report_runless_asset_event(AssetMaterialization(NAMES.model))

    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.skip_message is None
    assert len(execution.run_requests) == 1


def test_a_materialization_under_the_pre_factory_key_does_not_count(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    """Materialization under the old asset key cannot unblock monitoring before the renamed model is trained."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    dagster_instance.report_runless_asset_event(AssetMaterialization("trained_forecaster_model"))

    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []


def test_monitoring_skips_as_a_mismatch_when_only_the_model_store_has_a_model(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_store: ModelStore
) -> None:
    """A rebuilt Dagster instance beside a kept data/models has no metrics for monitoring to read."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    install_model_double(model_store)

    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert "Training record and model directory disagree" in execution.skip_message
    assert f"Run {NAMES.training_job} once" in execution.skip_message


def test_monitoring_runs_when_only_the_training_record_has_a_model(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    """Monitoring reads the recorded metrics, never the model directory."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    dagster_instance.report_runless_asset_event(AssetMaterialization(NAMES.model))

    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert len(execution.run_requests) == 1


def test_training_runs_whatever_the_model_state_once_accumulation_is_met(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_store: ModelStore
) -> None:
    """Retraining is the remedy for a mismatch, so the training schedule never waits on it."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    install_model_double(model_store)

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert len(execution.run_requests) == 1


def _unreadable(*_args, **_kwargs):
    raise RuntimeError("cannot read")


def test_training_reads_only_the_accumulation_gate(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable training record or model directory cannot break the training tick."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    monkeypatch.setattr(dagster_instance, "get_latest_materialization_event", _unreadable)
    monkeypatch.setattr(ModelStore, "has_active_model", _unreadable)

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.skip_message is None
    assert len(execution.run_requests) == 1
