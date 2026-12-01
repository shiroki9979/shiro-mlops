"""Container smoke check: schedules, per-task readiness, forecast issuing, load source constraint.

Run inside the Dagster container so the loaded code, DAGSTER_HOME instance, and
TimescaleDB connection are the deployed ones::

    python -m shiro_mlops.pipelines.smoke_check [--require-ready] [--task TASK_ID]

Exit status is 1 when any check fails, or when ``--require-ready`` is given and a
check is still waiting (for example during the cold-start accumulation, or while
``issued_forecast_schedule`` stays off until the first successful training run).
``--task`` keeps the shared ingestion, issuing, track record, export and load source
constraint checks and limits task checks to one task, so a task whose threshold is met can be accepted
while another still accumulates.
The check only evaluates schedule functions; it never launches a run.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from dagster import DagsterInstance, Definitions, ScheduleDefinition, build_schedule_context

# Dagster 未公開排程狀態型別；僅此處依賴內部路徑，升級時由離線測試揭露破壞。
from dagster._core.scheduler.instigation import InstigatorType

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ, taiwan_now
from shiro_mlops.data.hourly_actual_load import is_stale_load_anchor
from shiro_mlops.data.hourly_actual_load_store import ADD_SOURCE_NOT_NULL
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.cold_start import ColdStart, ColdStartStage, read_model_presence
from shiro_mlops.pipelines.schedules import (
    CWA_INGESTION_ASSETS,
    HOURLY_ACTUAL_LOAD_ASSET,
    TAIPOWER_REALTIME_SNAPSHOT_ASSETS,
)
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.tasks.definition import TaskDefinition
from shiro_mlops.tasks.deployed import deployed_task, deployed_tasks
from shiro_mlops.tasks.runner import TaskRuntime, check_training_readiness

CLI_DESCRIPTION = (
    "Container smoke check: schedule configuration, per-task readiness, forecast issuing, "
    "and the load source constraint."
)

# 任務的訓練與監控只能讀 raw_taipower_load 資料表；執行下列資產即代表會讀快照表或呼叫外部 API。
FORBIDDEN_IN_LOAD_CONSUMERS = frozenset(
    (*TAIPOWER_REALTIME_SNAPSHOT_ASSETS, *CWA_INGESTION_ASSETS, HOURLY_ACTUAL_LOAD_ASSET)
)


LOAD_SOURCE_CHECK = "raw_taipower_load source constraint"
REMOVE_LEGACY_ROWS_GUIDE = "docs/how-to/remove-legacy-d015046-load-rows.md"


class CheckStatus(StrEnum):
    PASS = "PASS"
    WAIT = "WAIT"
    FAIL = "FAIL"


@dataclass(frozen=True)
class ExpectedSchedule:
    """Deployed schedule contract from docs/reference/dagster-schedules.md.

    The fixed contracts below restate names and crons instead of importing them from
    the modules that define the schedules, so deployment drift fails the comparison.
    Only job, cron and timezone are compared with the registered schedule; the
    remaining fields say how a registered schedule that is not running reports.
    """

    job_name: str
    cron_schedule: str | Sequence[str]
    execution_timezone: str | None
    status_when_stopped: CheckStatus = field(default=CheckStatus.FAIL, compare=False, repr=False)
    turn_on_after: str | None = field(default=None, compare=False, repr=False)


# 擷取排程的固定契約；任務排程的期望值由任務設定推導（見 expected_schedules）。
EXPECTED_SCHEDULES: dict[str, ExpectedSchedule] = {
    "taipower_supply_demand_snapshot_schedule": ExpectedSchedule(
        "taipower_supply_demand_snapshot_job", "*/10 * * * *", TAIWAN_TZ
    ),
    "hourly_actual_load_schedule": ExpectedSchedule(
        "hourly_actual_load_job", "5 * * * *", TAIWAN_TZ
    ),
    "cwa_observation_ingestion_job_schedule": ExpectedSchedule(
        "cwa_observation_ingestion_job", "10 * * * *", TAIWAN_TZ
    ),
    "cwa_forecast_ingestion_job_schedule": ExpectedSchedule(
        "cwa_forecast_ingestion_job", "40 * * * *", TAIWAN_TZ
    ),
}

# SYNC(src/shiro_mlops/pipelines/issuing.py, src/shiro_mlops/pipelines/issued_forecast.py, docs/reference/dagster-schedules.md): 排程名稱在
# issuing.py，job 與 cron 在 issued_forecast.py，連同文件第 6 項一起修改
ISSUED_FORECAST_SCHEDULES: dict[str, ExpectedSchedule] = {
    "issued_forecast_schedule": ExpectedSchedule(
        "issued_forecast_job",
        "15 * * * *",
        TAIWAN_TZ,
        # WHY-NOT(status_when_stopped): 冷啟動期間刻意停用、首次訓練成功後才開啟，停用不算 FAIL；
        # 但未開啟的每一小時都不會留下已發布預報且無法回補，所以回報 WAIT 讓 --require-ready 擋下。
        status_when_stopped=CheckStatus.WAIT,
        turn_on_after="the first successful training run",
    ),
}


# SYNC(src/shiro_mlops/pipelines/forecast_track_record.py, docs/reference/dagster-schedules.md): 排程名稱、
# job 與 cron 三處一起修改（文件第 7 項）
FORECAST_TRACK_RECORD_SCHEDULES: dict[str, ExpectedSchedule] = {
    "forecast_track_record_schedule": ExpectedSchedule(
        "forecast_track_record_job",
        "25 * * * *",
        TAIWAN_TZ,
        # WHY-NOT(status_when_stopped): 彙整不依賴模型，尚無已發布預報時照常產出 0 天，
        # 冷啟動時就與擷取排程一起開啟，所以停用是部署錯誤，不比照發布排程回報 WAIT。
        status_when_stopped=CheckStatus.FAIL,
    ),
}


# SYNC(src/shiro_mlops/pipelines/forecast_view_export.py, docs/reference/dagster-schedules.md): 排程名稱、
# job 與 cron 三處一起修改（文件第 8 項）
FORECAST_VIEW_EXPORT_SCHEDULES: dict[str, ExpectedSchedule] = {
    "forecast_view_export_schedule": ExpectedSchedule(
        "forecast_view_export_job",
        "35 * * * *",
        TAIWAN_TZ,
        # WHY-NOT(status_when_stopped): 匯出不依賴模型，尚無已發布預報時照常寫出空狀態，
        # 冷啟動時就與預報實績排程一起開啟，所以停用是部署錯誤，不比照發布排程回報 WAIT。
        status_when_stopped=CheckStatus.FAIL,
    ),
}


# WHY-NOT(_MODEL_STATUS): 兩邊都沒有模型的三個階段刻意不列出、回報 WAIT，首次訓練前本來就沒有模型，不算失敗。
_MODEL_STATUS = {
    ColdStartStage.TRAINED: CheckStatus.PASS,
    ColdStartStage.RECORD_DIRECTORY_MISMATCH: CheckStatus.FAIL,
}


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True)
class Deployment:
    """One deployment under check at ``now``: its code, composition root, and Dagster instance."""

    defs: Definitions
    repository: TimeSeriesRepository
    instance: DagsterInstance
    now: datetime


# 受檢任務：未指定時為全部已部署任務。
Tasks = Mapping[str, TaskDefinition]


def run_smoke_check(deployment: Deployment, task_id: str | None = None) -> list[CheckResult]:
    """Run every check against one deployment; ``task_id`` limits task checks to that task."""
    tasks = deployed_tasks() if task_id is None else {task_id: deployed_task(task_id)}
    running = running_schedule_names(deployment.instance)
    return [
        *check_schedule_configuration(deployment.defs, running, tasks),
        *check_load_consumer_boundaries(deployment.defs, tasks),
        *check_downstream_readiness(deployment, tasks),
        *check_issued_forecast_ticks(deployment),
        check_load_source_constraint(deployment),
    ]


def expected_schedules(tasks: Tasks | None = None) -> dict[str, ExpectedSchedule]:
    """Ingestion, issuing, track record and export schedules from docs/reference/dagster-schedules.md plus each checked task's two schedules."""
    expected = {
        **EXPECTED_SCHEDULES,
        **ISSUED_FORECAST_SCHEDULES,
        **FORECAST_TRACK_RECORD_SCHEDULES,
        **FORECAST_VIEW_EXPORT_SCHEDULES,
    }
    for task in (tasks or deployed_tasks()).values():
        names = TaskPipelineNames(task.task_id)
        expected[names.training_schedule] = ExpectedSchedule(
            names.training_job, task.schedule.training, TAIWAN_TZ
        )
        expected[names.monitoring_schedule] = ExpectedSchedule(
            names.monitoring_job, task.schedule.monitoring, TAIWAN_TZ
        )
    return expected


def check_schedule_configuration(
    defs: Definitions, running: frozenset[str], tasks: Tasks | None = None
) -> list[CheckResult]:
    """Each expected schedule is registered with its job, cron, and timezone, and is running."""
    registered = {
        schedule.name: schedule
        for schedule in defs.schedules or ()
        if isinstance(schedule, ScheduleDefinition)
    }
    return [
        _check_schedule(name, expected, registered.get(name), running)
        for name, expected in expected_schedules(tasks).items()
    ]


def check_load_consumer_boundaries(
    defs: Definitions, tasks: Tasks | None = None
) -> list[CheckResult]:
    """Task training and monitoring jobs read persisted load only, never snapshots or APIs."""
    return [
        _check_load_consumer(defs, job_name, load_reader)
        for job_name, load_reader in _load_consumer_jobs(tasks).items()
    ]


def check_downstream_readiness(
    deployment: Deployment, tasks: Tasks | None = None
) -> list[CheckResult]:
    """Per task: load accumulation, its freshness, its cold-start model stage, and what the next two ticks do."""
    return [
        result
        for task in (tasks or deployed_tasks()).values()
        for result in _check_task_readiness(deployment, task)
    ]


def check_issued_forecast_ticks(deployment: Deployment) -> list[CheckResult]:
    """What the next issuing tick does, for example skipping until the first trained model."""
    return [_check_tick(deployment, name) for name in ISSUED_FORECAST_SCHEDULES]


def check_load_source_constraint(deployment: Deployment) -> CheckResult:
    """An upgraded database matches the fresh schema once ``source`` is ``NOT NULL``."""
    store = deployment.repository.hourly_actual_load_store
    try:
        allows_null = store.source_allows_null()
        legacy_rows = store.accumulation().legacy_rows if allows_null else 0
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return CheckResult(
            LOAD_SOURCE_CHECK,
            CheckStatus.FAIL,
            f"Cannot read raw_taipower_load: {_summarize(error)}",
        )
    if not allows_null:
        return CheckResult(
            LOAD_SOURCE_CHECK, CheckStatus.PASS, "source is NOT NULL, as the data contract requires"
        )
    if legacy_rows == 0:
        return CheckResult(
            LOAD_SOURCE_CHECK,
            CheckStatus.FAIL,
            "legacy rows are gone but source still allows NULL; run "
            f"'{ADD_SOURCE_NOT_NULL};' ({REMOVE_LEGACY_ROWS_GUIDE} section 5)",
        )
    return CheckResult(
        LOAD_SOURCE_CHECK,
        CheckStatus.WAIT,
        f"source still allows NULL with {legacy_rows} legacy row(s); inventory, back up and "
        f"remove them, then add NOT NULL ({REMOVE_LEGACY_ROWS_GUIDE} from section 3)",
    )


def running_schedule_names(instance: DagsterInstance) -> frozenset[str]:
    """Names of schedules the instance's daemon will tick."""
    states = instance.all_instigator_state(instigator_type=InstigatorType.SCHEDULE)
    return frozenset(state.name for state in states if state.is_running)


def exit_code(results: Iterable[CheckResult], require_ready: bool) -> int:
    statuses = {result.status for result in results}
    if CheckStatus.FAIL in statuses:
        return 1
    if require_ready and CheckStatus.WAIT in statuses:
        return 1
    return 0


def format_report(results: Iterable[CheckResult]) -> str:
    results = list(results)
    lines = [f"[{result.status}] {result.name}: {result.detail}" for result in results]
    counts = {status: sum(r.status is status for r in results) for status in CheckStatus}
    lines.append(
        f"Summary: {counts[CheckStatus.PASS]} pass, {counts[CheckStatus.WAIT]} wait, "
        f"{counts[CheckStatus.FAIL]} fail"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument(
        "--require-ready",
        action="store_true",
        help="Also fail while any check is still waiting, including a stopped issuing schedule.",
    )
    parser.add_argument(
        "--task",
        choices=sorted(deployed_tasks()),
        help=(
            "Check only this task, plus the shared ingestion, issuing, track record "
            "and export schedules and the load source constraint."
        ),
    )
    args = parser.parse_args(argv)

    from shiro_mlops.pipelines.definitions import defs

    now = taiwan_now().to_pydatetime()
    with DagsterInstance.get() as instance:
        deployment = Deployment(defs, TimeSeriesRepository(auto_init=False), instance, now)
        results = run_smoke_check(deployment, task_id=args.task)
    print(format_report(results))
    return exit_code(results, require_ready=args.require_ready)


def _check_schedule(
    name: str,
    expected: ExpectedSchedule,
    schedule: ScheduleDefinition | None,
    running: frozenset[str],
) -> CheckResult:
    check_name = f"schedule {name}"
    if schedule is None:
        return CheckResult(check_name, CheckStatus.FAIL, "not registered in Definitions")
    actual = ExpectedSchedule(
        schedule.job_name, schedule.cron_schedule, schedule.execution_timezone
    )
    if actual != expected:
        return CheckResult(check_name, CheckStatus.FAIL, f"expected {expected}, found {actual}")
    timezone = expected.execution_timezone or "UTC"
    summary = f"{expected.job_name} at '{expected.cron_schedule}' ({timezone})"
    if name not in running:
        detail = f"{summary} is registered but not running; turn it on in the Dagster UI"
        if expected.turn_on_after is not None:
            detail += f" after {expected.turn_on_after}"
        return CheckResult(check_name, expected.status_when_stopped, detail)
    return CheckResult(check_name, CheckStatus.PASS, f"{summary}, running")


def _check_load_consumer(defs: Definitions, job_name: str, load_reader: str) -> CheckResult:
    check_name = f"job {job_name}"
    try:
        job = defs.resolve_job_def(job_name)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return CheckResult(check_name, CheckStatus.FAIL, f"cannot resolve job: {_summarize(error)}")
    selected = {key.to_user_string() for key in job.asset_layer.executable_asset_keys}
    problems = []
    if load_reader not in selected:
        problems.append(f"missing {load_reader}")
    leaked = sorted(selected & FORBIDDEN_IN_LOAD_CONSUMERS)
    if leaked:
        problems.append(f"must not execute {', '.join(leaked)}")
    if problems:
        return CheckResult(check_name, CheckStatus.FAIL, "; ".join(problems))
    return CheckResult(check_name, CheckStatus.PASS, f"reads raw_taipower_load via {load_reader}")


def _load_consumer_jobs(tasks: Tasks | None = None) -> dict[str, str]:
    """Which asset of each task job reads the raw_taipower_load table."""
    jobs: dict[str, str] = {}
    for task_id in tasks or deployed_tasks():
        names = TaskPipelineNames(task_id)
        jobs[names.training_job] = names.features
        jobs[names.monitoring_job] = names.monitoring
    return jobs


def _check_task_readiness(deployment: Deployment, task: TaskDefinition) -> list[CheckResult]:
    names = TaskPipelineNames(task.task_id)
    accumulation, freshness = _readiness_check_names(task)
    model_check = f"{task.task_id} model"
    ticks = (names.training_schedule, names.monitoring_schedule)
    runtime = TaskRuntime.from_composition_root(deployment.repository)
    try:
        readiness = check_training_readiness(task, runtime)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        detail = f"Cannot read raw_taipower_load: {_summarize(error)}"
        return [
            CheckResult(name, CheckStatus.FAIL, detail)
            for name in (accumulation, freshness, model_check, *(f"tick {tick}" for tick in ticks))
        ]
    return [
        CheckResult(
            accumulation,
            CheckStatus.PASS if readiness.ready else CheckStatus.WAIT,
            readiness.reason,
        ),
        _check_load_freshness(task, readiness.latest_hour, deployment.now),
        _check_model(deployment, task, readiness, model_check),
        *(_check_tick(deployment, tick) for tick in ticks),
    ]


def _check_model(
    deployment: Deployment,
    task: TaskDefinition,
    readiness: TrainingLoadReadiness,
    check_name: str,
) -> CheckResult:
    """The cold-start stage the schedules read: a record/directory mismatch fails without --require-ready."""
    try:
        models = read_model_presence(
            task.task_id, instance=deployment.instance, models_root=settings.models_dir
        )
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return CheckResult(
            check_name,
            CheckStatus.FAIL,
            f"Cannot read the training record or model directory: {_summarize(error)}",
        )
    cold_start = ColdStart(models=models, readiness=readiness)
    return CheckResult(
        check_name,
        _MODEL_STATUS.get(cold_start.stage, CheckStatus.WAIT),
        f"{cold_start.stage.name}: {cold_start.reason}",
    )


def _readiness_check_names(task: TaskDefinition) -> tuple[str, str]:
    return f"{task.task_id} load accumulation", f"{task.task_id} load freshness"


def _check_load_freshness(
    task: TaskDefinition, latest_hour: datetime | None, now: datetime
) -> CheckResult:
    """A stale newest hour means snapshot capture or hourly derivation stopped accumulating."""
    _, check_name = _readiness_check_names(task)
    if latest_hour is None:
        return CheckResult(
            check_name, CheckStatus.WAIT, "no derived hourly actual load persisted yet"
        )
    max_lag_hours = task.policies.stale_anchor_max_lag_hours
    max_lag = timedelta(hours=max_lag_hours)
    lag = now - latest_hour
    detail = f"latest derived hour {latest_hour.isoformat()} lags {now.isoformat()} by {lag}"
    if is_stale_load_anchor(latest_hour, now, max_lag_hours):
        return CheckResult(
            check_name,
            CheckStatus.FAIL,
            f"{detail} (> {max_lag}); accumulation has stalled",
        )
    return CheckResult(check_name, CheckStatus.PASS, detail)


def _check_tick(deployment: Deployment, schedule_name: str) -> CheckResult:
    """Evaluate the deployed schedule function exactly as the daemon would at ``now``."""
    check_name = f"tick {schedule_name}"
    try:
        # WHY-NOT(build_schedule_context): 以 with 關閉 context 開啟的 instance；不關閉時 tick 失敗的
        # traceback 循環會讓它延到之後才回收，回收時把 Dagster 的 defs state storage 還原成已關閉的 instance。
        with build_schedule_context(
            instance=deployment.instance,
            scheduled_execution_time=deployment.now.replace(tzinfo=ZoneInfo(TAIWAN_TZ)),
            resources={"time_series_repo": deployment.repository},
        ) as context:
            execution = deployment.defs.resolve_schedule_def(schedule_name).evaluate_tick(context)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return CheckResult(
            check_name, CheckStatus.FAIL, f"tick evaluation failed: {_summarize(error)}"
        )
    if execution.run_requests:
        return CheckResult(check_name, CheckStatus.PASS, "would request a run")
    return CheckResult(check_name, CheckStatus.WAIT, f"would skip: {execution.skip_message}")


def _summarize(error: Exception) -> str:
    """Keep one report line per check; driver errors append multi-line hints."""
    lines = str(error).strip().splitlines()
    return f"{type(error).__name__}: {lines[0] if lines else ''}"


if __name__ == "__main__":
    sys.exit(main())
