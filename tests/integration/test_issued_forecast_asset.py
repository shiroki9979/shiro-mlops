"""Issuing a forecast end to end: schedule tick, Dagster job, runner and the issued-forecast store.

Here: which runs issue, and how each issuing outcome becomes a materialization or a
``Failure``. What decides the outcome is tested in tests/integration/test_issuing.py.
"""

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dagster import AssetMaterialization, Definitions, MetadataValue, build_schedule_context

from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.definition import replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_tasks
from shiro_mlops.ml_tasks.model_store import SavedModel
from shiro_mlops.pipelines.execution_origin import SCHEDULED_TICK_TAG
from shiro_mlops.pipelines.issued_forecast import MAX_ISSUE_START_DELAY
from shiro_mlops.pipelines.task_pipelines import (
    MLFLOW_MODEL_VERSION_METADATA,
    MODEL_SHA256_METADATA,
    TaskPipelineNames,
)
from tests.helpers import (
    canonical_observation_batch,
    hourly_load_with_weather,
    issued_forecast_definitions,
    model_host_on,
    runs_start_at,
    scheduler_launch_tags,
    tick_preview_launch_tags,
    train_and_install_forecast_model,
    write_derived_load,
)

TAIPEI = ZoneInfo("Asia/Taipei")
LOAD_ANCHOR = datetime(2026, 11, 20, 9, 0)
HOURS = 24 * 28
TICK = datetime(2026, 11, 20, 10, 15, tzinfo=TAIPEI)
ISSUED_AT = datetime(2026, 11, 20, 10, 15)
# 負載起點 09:00 落後 12:15 超過 3 小時。
STALE_TICK = datetime(2026, 11, 20, 12, 15, tzinfo=TAIPEI)
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
ISSUED_FORECAST_ASSET = NAMES.issued_forecast
ISSUED_FORECAST_JOB = NAMES.issued_forecast_job
issued_forecast, issued_forecast_job, issued_forecast_schedule = issued_forecast_definitions()
MLFLOW_VERSION = "7"
# 排程 daemon 正常啟動 run 只比 tick 晚幾秒。
ON_TIME = timedelta(seconds=4)


@pytest.fixture
def repo(test_repo: TimeSeriesRepository) -> TimeSeriesRepository:
    load, weather = hourly_load_with_weather(HOURS, LOAD_ANCHOR)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    return test_repo


@pytest.fixture
def trained(repo: TimeSeriesRepository, dagster_instance, isolated_models_dir: Path) -> SavedModel:
    """A trained, activated model on disk and the materialization that recorded it in MLflow."""
    saved = _train_and_save(repo, n_estimators=20)
    _report_model_materialization(
        dagster_instance,
        {MODEL_SHA256_METADATA: saved.sha256, MLFLOW_MODEL_VERSION_METADATA: MLFLOW_VERSION},
    )
    return saved


def _report_model_materialization(instance, metadata: dict) -> None:
    instance.report_runless_asset_event(AssetMaterialization(NAMES.model, metadata=metadata))


def _train_and_save(repo: TimeSeriesRepository, *, n_estimators: int) -> SavedModel:
    return train_and_install_forecast_model(
        repo,
        model_host_on(repo.engine),
        as_of=ISSUED_AT,
        min_training_hours=HOURS,
        n_estimators=n_estimators,
    )


def _job(repo: TimeSeriesRepository):
    return Definitions(
        assets=[issued_forecast],
        jobs=[issued_forecast_job],
        resources={"time_series_repo": repo},
    ).resolve_job_def(ISSUED_FORECAST_JOB)


def _issue(
    repo: TimeSeriesRepository,
    instance,
    tick: datetime = TICK,
    extra_tags: dict | None = None,
    *,
    started_after: timedelta | None = ON_TIME,
):
    """Evaluate the schedule at ``tick`` and run the job exactly as the daemon would.

    The run records it started ``started_after`` the tick, or has no start time with None.
    """
    execution = issued_forecast_schedule.evaluate_tick(
        build_schedule_context(
            instance=instance, scheduled_execution_time=tick, resources={"time_series_repo": repo}
        )
    )
    [request] = execution.run_requests
    with pytest.MonkeyPatch.context() as patch:
        runs_start_at(patch, instance, None if started_after is None else tick + started_after)
        return _job(repo).execute_in_process(
            run_config=request.run_config,
            instance=instance,
            tags={**scheduler_launch_tags(request), **(extra_tags or {})},
            raise_on_error=False,
        )


def _materialization_metadata(result) -> dict:
    [materialization] = result.asset_materializations_for_node(ISSUED_FORECAST_ASSET)
    return {key: value.value for key, value in materialization.metadata.items()}


def _failure(result):
    [failure] = [event for event in result.all_events if event.is_step_failure]
    return failure.step_failure_data.user_failure_data


def _failure_description(result) -> str:
    return _failure(result).description


def test_scheduled_tick_issues_the_168_hour_forecast_from_the_loaded_model(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    result = _issue(repo, dagster_instance)

    assert result.success
    issued = repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT)
    assert issued is not None
    assert issued.issued_at == ISSUED_AT
    assert issued.load_anchor == LOAD_ANCHOR
    assert issued.status == "degraded"  # 沒有 CWA 預報，天氣降級
    assert issued.model_sha256 == trained.sha256
    assert issued.mlflow_model_version == MLFLOW_VERSION
    assert issued.import_state is None
    assert len(issued.steps) == 168
    assert issued.steps[0].target_hour == LOAD_ANCHOR + timedelta(hours=1)
    assert issued.steps[-1].target_hour == LOAD_ANCHOR + timedelta(hours=168)
    assert all(step.predicted_load_mw > 0 for step in issued.steps)
    assert _materialization_metadata(result) == {
        "issued_at": ISSUED_AT.isoformat(),
        "already_issued": False,
        "load_anchor": LOAD_ANCHOR.isoformat(),
        "status": "degraded",
        MODEL_SHA256_METADATA: trained.sha256,
        "steps": 168,
    }


def test_issuing_the_same_tick_again_keeps_the_first_record(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    _issue(repo, dagster_instance)
    first = repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT)
    # 同一 tick 重跑前模型已換新；保存內容仍須是第一次發布的那份。
    assert _train_and_save(repo, n_estimators=10).sha256 != trained.sha256

    result = _issue(repo, dagster_instance)

    assert result.success
    assert _materialization_metadata(result) == {
        "issued_at": ISSUED_AT.isoformat(),
        "already_issued": True,
    }
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) == first


def test_run_started_exactly_at_the_limit_after_its_tick_still_issues(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    result = _issue(repo, dagster_instance, started_after=MAX_ISSUE_START_DELAY)

    assert result.success
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is not None


def test_run_started_later_than_the_limit_after_its_tick_fails_and_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    """A tick caught up after downtime, or a run left queued, would anchor on load stored later."""
    result = _issue(
        repo, dagster_instance, started_after=MAX_ISSUE_START_DELAY + timedelta(seconds=1)
    )

    assert not result.success
    failure = _failure(result)
    assert failure.description.startswith(
        "This run started at 2026-11-20T10:45:01, more than 30 minutes after its scheduled "
        "tick 2026-11-20T10:15:00"
    )
    assert failure.metadata["issued_at"] == MetadataValue.text(ISSUED_AT.isoformat())
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_run_without_a_recorded_start_time_fails_and_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    """Nothing shows such a run started on time, so it is not allowed to issue at the tick."""
    result = _issue(repo, dagster_instance, started_after=None)

    assert not result.success
    failure = _failure(result)
    assert failure.description.startswith("This run has no recorded start time")
    assert "2026-11-20T10:15:00" in failure.description
    assert failure.metadata["issued_at"] == MetadataValue.text(ISSUED_AT.isoformat())
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_forecast_the_runner_cannot_produce_fails_the_run_naming_the_issue_time(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    issued_at = STALE_TICK.replace(tzinfo=None)

    result = _issue(repo, dagster_instance, tick=STALE_TICK)

    assert not result.success
    failure = _failure(result)
    assert "Stale load anchor" in failure.description
    assert failure.metadata["issued_at"] == MetadataValue.text(issued_at.isoformat())
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, issued_at) is None


@pytest.mark.parametrize(
    "lineage_tags",
    [
        pytest.param(
            {"dagster/parent_run_id": "failed-run", "dagster/root_run_id": "failed-run"},
            id="ui-re-execution",
        ),
        pytest.param({"dagster/parent_run_id": "failed-run"}, id="parent-only"),
        pytest.param({"dagster/root_run_id": "failed-run"}, id="root-only"),
    ],
)
def test_re_executed_scheduled_run_fails_and_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel, lineage_tags: dict
) -> None:
    """Re-execution copies the tick's tags and issue time, yet would read load stored after it."""
    result = _issue(repo, dagster_instance, extra_tags=lineage_tags)

    assert not result.success
    assert "re-execut" in _failure_description(result)
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_manual_run_without_a_tick_fails_and_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    result = _job(repo).execute_in_process(instance=dagster_instance, raise_on_error=False)

    assert not result.success
    assert "scheduled tick" in _failure_description(result)
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_hand_launched_run_with_an_issue_time_but_no_tick_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    """Typing an issue time into the launchpad is not a scheduled issue; nothing is backfilled."""
    result = _job(repo).execute_in_process(
        instance=dagster_instance,
        tags={SCHEDULED_TICK_TAG: ISSUED_AT.isoformat()},
        raise_on_error=False,
    )

    assert not result.success
    assert "scheduled tick" in _failure_description(result)
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


@pytest.mark.parametrize(
    "preview_tick",
    [
        pytest.param(TICK - timedelta(hours=10), id="oldest-past-tick"),
        pytest.param(TICK, id="tick-that-has-not-issued"),
        pytest.param(TICK + timedelta(hours=1), id="next-future-tick"),
    ],
)
def test_run_launched_from_the_schedule_tick_preview_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel, preview_tick: datetime
) -> None:
    """The preview offers past and future ticks; launching one would backfill or pre-issue."""
    result = _job(repo).execute_in_process(
        instance=dagster_instance,
        tags=tick_preview_launch_tags(
            issued_forecast_schedule,
            preview_tick,
            instance=dagster_instance,
            resources={"time_series_repo": repo},
        ),
        raise_on_error=False,
    )

    assert not result.success
    assert "scheduled tick" in _failure_description(result)
    assert (
        repo.issued_forecast_store.fetch(
            DYNAMIC_HORIZON_FORECAST, preview_tick.replace(tzinfo=None)
        )
        is None
    )


def test_model_directory_removed_after_the_tick_fails_with_the_stage_reason(
    repo: TimeSeriesRepository,
    dagster_instance,
    trained: SavedModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution = issued_forecast_schedule.evaluate_tick(
        build_schedule_context(
            instance=dagster_instance,
            scheduled_execution_time=TICK,
            resources={"time_series_repo": repo},
        )
    )
    [request] = execution.run_requests
    shutil.rmtree(trained.directory)
    runs_start_at(monkeypatch, dagster_instance, TICK + ON_TIME)

    result = _job(repo).execute_in_process(
        run_config=request.run_config,
        instance=dagster_instance,
        tags=scheduler_launch_tags(request),
        raise_on_error=False,
    )

    assert not result.success
    failure = _failure(result)
    assert f"The serving model {trained.sha256} is not stored" in failure.description
    assert NAMES.training_job not in failure.description
    assert failure.metadata["issued_at"] == MetadataValue.text(ISSUED_AT.isoformat())
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_an_activated_model_whose_files_changed_issues_nothing(
    repo: TimeSeriesRepository, dagster_instance, trained: SavedModel
) -> None:
    """An issued forecast is kept for good; files that no longer hash to their name are not servable."""
    (trained.directory / "declaration.json").rename(trained.directory / "metadata.json")

    result = _issue(repo, dagster_instance)

    assert not result.success
    description = _failure_description(result)
    assert trained.sha256 in description
    assert "not servable" in description
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is None


def test_a_model_issues_by_its_declaration_when_training_params_changed(
    repo: TimeSeriesRepository,
    dagster_instance,
    trained: SavedModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing ``[training.params]`` trains the next model; the installed one keeps its recipe."""
    tasks = deployed_tasks()
    shipped = tasks[DYNAMIC_HORIZON_FORECAST]
    monkeypatch.setitem(
        tasks,
        DYNAMIC_HORIZON_FORECAST,
        replace_training(
            shipped,
            params=require_training(shipped).params.model_copy(update={"lags": [1, 2, 24, 48]}),
        ),
    )

    result = _issue(repo, dagster_instance)

    assert result.success
    assert repo.issued_forecast_store.fetch(DYNAMIC_HORIZON_FORECAST, ISSUED_AT) is not None
