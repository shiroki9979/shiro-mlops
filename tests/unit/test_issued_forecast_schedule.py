"""Contract tests for the issued forecast schedule and job (ADR-0013)."""

import shutil
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from dagster import AssetKey, build_schedule_context
from dagster._core.errors import ScheduleExecutionError
from sqlalchemy import text

from shiro_mlops.data.gate_verdict_store import Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from shiro_mlops.pipelines.definitions import defs
from shiro_mlops.pipelines.execution_origin import SCHEDULE_NAME_TAG, SCHEDULED_TICK_TAG
from shiro_mlops.pipelines.schedules import (
    CWA_INGESTION_ASSETS,
    HOURLY_ACTUAL_LOAD_ASSET,
    TAIPOWER_REALTIME_SNAPSHOT_ASSETS,
)
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from tests.helpers import (
    ModelHost,
    install_model_double,
    issued_forecast_definitions,
    record_verdict,
    selected_asset_names,
    task_jobs,
    unactivated_model_double,
)

NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
ISSUED_FORECAST_ASSET = NAMES.issued_forecast
issued_forecast, issued_forecast_job, issued_forecast_schedule = issued_forecast_definitions()

# 2026-11-20 02:15 UTC 即台灣 10:15，發布時刻不取整點。
TICK = datetime(2026, 11, 20, 2, 15, tzinfo=ZoneInfo("UTC"))
ISSUED_AT = datetime(2026, 11, 20, 10, 15)

pytestmark = pytest.mark.usefixtures("isolated_models_dir")


def _evaluate(instance, repository: TimeSeriesRepository, tick: datetime | None = TICK):
    # WHY-NOT(context): 以 with 關閉，理由同 tests/unit/test_task_schedules.py 的 _tick：tick 失敗時未關閉的
    # context 會活過 instance，讓同一個行程的其他測試失敗。
    with build_schedule_context(
        instance=instance,
        scheduled_execution_time=tick,
        resources={"time_series_repo": repository},
    ) as context:
        return issued_forecast_schedule.evaluate_tick(context)


def test_schedule_issues_at_a_quarter_past_every_taiwan_hour() -> None:
    schedule = defs.resolve_schedule_def(NAMES.issued_forecast_schedule)

    assert schedule.cron_schedule == "15 * * * *"
    assert schedule.execution_timezone == "Asia/Taipei"
    assert schedule.job_name == NAMES.issued_forecast_job


def test_schedule_tick_becomes_the_taiwan_local_issue_time(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    """The tick reaches the asset as a run tag, never as config an operator could type in."""
    install_model_double(model_host)

    execution = _evaluate(dagster_instance, test_repo)

    [request] = execution.run_requests
    assert request.run_key == "2026-11-20T10:15:00"
    assert request.tags == {
        SCHEDULE_NAME_TAG: NAMES.issued_forecast_schedule,
        SCHEDULED_TICK_TAG: "2026-11-20T10:15:00",
    }
    assert not request.run_config


def test_schedule_evaluated_without_a_tick_requests_nothing(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    """Only a scheduled tick has an issue time; a manual evaluation must not issue."""
    install_model_double(model_host)

    execution = _evaluate(dagster_instance, test_repo, tick=None)

    assert execution.run_requests == []
    assert execution.skip_message


def test_schedule_skips_with_a_fixed_reason_before_any_training_result_met_the_gate(
    dagster_instance, test_repo: TimeSeriesRepository
) -> None:
    execution = _evaluate(dagster_instance, test_repo)

    assert execution.run_requests == []
    assert execution.skip_message == (
        "No platform training result of dynamic_horizon_forecast has a gate verdict yet, and "
        "no model serves."
    )


def test_schedule_skips_with_the_verdict_of_a_first_training_that_lost_the_gate(
    dagster_instance, test_repo: TimeSeriesRepository
) -> None:
    record_verdict(
        test_repo.engine,
        DYNAMIC_HORIZON_FORECAST,
        "1" * 64,
        verdict=Verdict.INCONCLUSIVE,
        report={"reason": "too few pair days"},
        at=ISSUED_AT,
    )

    execution = _evaluate(dagster_instance, test_repo)

    assert execution.run_requests == []
    assert "inconclusive at 2026-11-20T10:15:00: too few pair days" in execution.skip_message


def test_schedule_skips_while_the_gate_winner_awaits_activation(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    winner = unactivated_model_double(model_host).sha256
    record_verdict(test_repo.engine, DYNAMIC_HORIZON_FORECAST, winner, at=ISSUED_AT)

    execution = _evaluate(dagster_instance, test_repo)

    assert execution.run_requests == []
    assert winner in execution.skip_message
    assert "'dynamic_horizon_forecast desired state'" in execution.skip_message


@pytest.mark.parametrize("load", ["unreadable", "short"])
def test_schedule_issues_whatever_the_load_table_holds(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository, load: str
) -> None:
    """No hour is stored, so the minimum accumulation is unmet; or the table cannot be read at all."""
    install_model_double(model_host)
    if load == "unreadable":
        with test_repo.engine.begin() as connection:
            connection.execute(text("DROP TABLE raw_taipower_load"))

    execution = _evaluate(dagster_instance, test_repo)

    assert len(execution.run_requests) == 1


def test_unreadable_gate_verdicts_fail_the_tick_while_a_model_serves(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    """Issuing reads one snapshot, verdicts included: the hour is lost, so the tick fails, never skips."""
    install_model_double(model_host)
    with test_repo.engine.begin() as connection:
        connection.execute(text("DROP TABLE gate_verdict"))

    with pytest.raises(ScheduleExecutionError) as failed:
        _evaluate(dagster_instance, test_repo)

    assert "gate_verdict" in str(failed.value.user_exception)


def test_schedule_issues_from_the_activated_model_after_the_dagster_instance_is_rebuilt(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    """`docker compose down -v` drops the instance but keeps data/models: every hour must still issue."""
    install_model_double(model_host)

    execution = _evaluate(dagster_instance, test_repo)

    [request] = execution.run_requests
    assert request.run_key == "2026-11-20T10:15:00"


def test_schedule_skips_and_names_a_serving_model_that_is_not_stored(
    dagster_instance, model_host: ModelHost, test_repo: TimeSeriesRepository
) -> None:
    """A run would only fail loading the model, so the tick names what is missing instead."""
    saved = install_model_double(model_host)
    shutil.rmtree(saved.directory)

    execution = _evaluate(dagster_instance, test_repo)

    assert execution.run_requests == []
    assert str(saved.directory) in execution.skip_message
    assert "training_job" not in execution.skip_message


def test_issued_forecast_job_selects_only_the_issued_forecast() -> None:
    selected = selected_asset_names(issued_forecast_job)

    assert selected == {ISSUED_FORECAST_ASSET}
    assert selected.isdisjoint(TAIPOWER_REALTIME_SNAPSHOT_ASSETS)
    assert selected.isdisjoint(CWA_INGESTION_ASSETS)
    assert HOURLY_ACTUAL_LOAD_ASSET not in selected


def test_task_jobs_never_select_the_issued_forecast() -> None:
    """Training at 00:00 has no tick; it must not drag an issue along downstream."""
    for job in task_jobs():
        assert ISSUED_FORECAST_ASSET not in selected_asset_names(job), job.name


def test_issued_forecast_lineage_depends_only_on_ingested_inputs() -> None:
    node = defs.resolve_asset_graph().get(AssetKey(ISSUED_FORECAST_ASSET))

    parents = {key.to_user_string() for key in node.parent_keys}

    assert parents == {HOURLY_ACTUAL_LOAD_ASSET, *CWA_INGESTION_ASSETS}


def test_issued_forecast_never_retries() -> None:
    """A retry keeps the original tick as as_of but would read load stored after it."""
    assert issued_forecast.op.retry_policy is None
    assert issued_forecast_job.op_retry_policy is None
    assert defs.resolve_job_def(NAMES.issued_forecast_job).tags.get("dagster/max_retries") is None
