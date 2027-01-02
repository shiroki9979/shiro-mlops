"""Contract tests for generated task schedules: readiness from the task definition's policies."""

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dagster import Definitions, build_schedule_context
from dagster._core.errors import ScheduleExecutionError
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.serving_state import ServingStateError
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.execution_origin import SCHEDULE_NAME_TAG, SCHEDULED_TICK_TAG
from shiro_mlops.pipelines.schedules import CWA_INGESTION_ASSETS, TAIPOWER_REALTIME_SNAPSHOT_ASSETS
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipeline
from tests.helpers import (
    ModelHost,
    derived_hourly_load,
    install_model_double,
    make_model_store_unreadable,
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
    # WHY-NOT(context): 以 with 關閉。tick 失敗時，例外的 traceback 會讓 context 活過 instance，之後才關閉就把
    # 已失效的 instance 留在 Dagster 的全域狀態裡，同一個行程的其他測試因此失敗。
    with build_schedule_context(
        instance=instance,
        scheduled_execution_time=TICK,
        resources={"time_series_repo": repository},
    ) as context:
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

    assert defs.resolve_schedule_def(NAMES.training_schedule).required_resource_keys == {
        "time_series_repo"
    }


def test_training_skips_with_accumulation_reason_during_cold_start(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours - 1, LAST_HOUR))

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert "23 valid hourly observations" in execution.skip_message
    assert "24 required" in execution.skip_message


def test_training_skips_while_legacy_rows_remain_although_accumulation_is_met(
    legacy_upgraded_engine: Engine, dagster_instance, min_hours: int
) -> None:
    write_derived_load(legacy_upgraded_engine, derived_hourly_load(min_hours, LAST_HOUR))

    execution = _tick(
        NAMES.training_schedule,
        TimeSeriesRepository(engine=legacy_upgraded_engine),
        dagster_instance,
    )

    assert execution.run_requests == []
    assert "legacy rows" in execution.skip_message


def test_training_skips_when_accumulation_falls_short_again_while_a_model_serves(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_host: ModelHost
) -> None:
    """For example after ``min_training_hours`` is raised: the stage stays serving, training skips."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours - 1, LAST_HOUR))
    install_model_double(model_host)

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.run_requests == []
    assert "23 valid hourly observations" in execution.skip_message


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


def test_an_unreadable_desired_state_fails_the_training_tick(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whether to train is unknown, so the tick neither trains nor passes for ``auto_train = false``."""
    deployed_tasks()
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))

    with pytest.raises(ScheduleExecutionError) as failed:
        _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert isinstance(failed.value.user_exception, ServingStateError)
    assert f"serving/{DYNAMIC_HORIZON_FORECAST}.toml" in str(failed.value.user_exception)


@pytest.mark.parametrize("schedule_name", [NAMES.training_schedule, NAMES.monitoring_schedule])
def test_task_schedules_tag_the_run_with_their_taiwan_local_tick(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, schedule_name: str
) -> None:
    """The tick reaches features and monitoring as a run tag, never as config an operator could type in."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))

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
    context = build_schedule_context(
        instance=dagster_instance, resources={"time_series_repo": test_repo}
    )

    [request] = _schedule(schedule_name).evaluate_tick(context).run_requests

    assert request.run_key is None
    assert SCHEDULED_TICK_TAG not in request.tags


def test_monitoring_runs_every_tick_without_a_model_or_accumulation(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    """Monitoring reports on the platform records even before a model serves, so it never skips."""
    execution = _tick(NAMES.monitoring_schedule, test_repo, dagster_instance)

    assert execution.skip_message is None
    assert len(execution.run_requests) == 1


def test_training_runs_whatever_the_model_state_once_accumulation_is_met(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_host: ModelHost
) -> None:
    """The training schedule reads the minimum accumulation alone, so a serving model does not stop it."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    install_model_double(model_host)

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert len(execution.run_requests) == 1


def test_training_reads_only_the_minimum_accumulation(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    isolated_models_dir: Path,
) -> None:
    """Unreadable gate verdicts and an unreadable model store cannot break the training tick."""
    write_derived_load(test_repo.engine, derived_hourly_load(min_hours, LAST_HOUR))
    with test_repo.engine.begin() as connection:
        connection.execute(text("DROP TABLE gate_verdict"))
    make_model_store_unreadable(isolated_models_dir)

    execution = _tick(NAMES.training_schedule, test_repo, dagster_instance)

    assert execution.skip_message is None
    assert len(execution.run_requests) == 1
