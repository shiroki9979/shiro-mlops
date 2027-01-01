"""Container smoke check: image dependencies, ingestion mode, last import, import states, schedule configuration, per-task readiness, desired state and serving model, forecast issuing, the load source constraint, and the last backup.

Run inside the Dagster container so the loaded code, DAGSTER_HOME instance, and
TimescaleDB connection are the deployed ones::

    python -m shiro_mlops.pipelines.smoke_check [--require-ready] [--task TASK_ID]

Exit status is 1 when any check fails, or when ``--require-ready`` is given and a
check is still waiting (for example during the cold-start accumulation, or while
each opted-in task's issuing schedule stays off until a model serves).
``--task`` keeps the shared ingestion mode, last import, import state, ingestion, issuing, track record, export, load
source constraint and backup checks and limits task checks to one task, so a task whose threshold is met can be accepted
while another still accumulates.
The ingestion mode decides which ingestion schedules are expected; it is read from the settings,
without connecting to S3. How the last import ended and each source's import state are read from
the database; the check never imports, and a last import that failed or was never recorded, like a
source that is not verified, waits instead of failing.
The image dependency check runs first; when the worktree locks other production
dependencies than the image installed, it is the only check reported.
The check only evaluates schedule functions; it never launches a run. It asks the
API at ``API_BASE_URL`` which model each task serves and compares that with the
newest activation.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.error import HTTPError
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from dagster import (
    DagsterInstance,
    DagsterRunStatus,
    Definitions,
    RunsFilter,
    ScheduleDefinition,
    build_schedule_context,
)

# Dagster 未公開排程狀態型別；僅此處依賴內部路徑，升級時由離線測試揭露破壞。
from dagster._core.scheduler.instigation import InstigatorType

from shiro_mlops.core.config import IngestionMode, settings
from shiro_mlops.core.datetime_utils import TAIWAN_TZ, taiwan_now
from shiro_mlops.core.image_dependencies import (
    ImageDependenciesMismatchError,
    verify_image_dependencies,
)
from shiro_mlops.data.activation_store import RecordedActivation
from shiro_mlops.data.hourly_actual_load import is_stale_load_anchor
from shiro_mlops.data.hourly_actual_load_store import ADD_SOURCE_NOT_NULL
from shiro_mlops.data.model_load_store import ModelLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.accumulation import TrainingLoadReadiness
from shiro_mlops.ml_tasks.definition import TaskDefinition
from shiro_mlops.ml_tasks.deployed import deployed_task, deployed_tasks
from shiro_mlops.ml_tasks.gate import ISSUE_MINUTE
from shiro_mlops.ml_tasks.model_versions import ModelVersions, open_model_versions
from shiro_mlops.ml_tasks.reconciler import ReconcileOutcome
from shiro_mlops.ml_tasks.runner import TaskRuntime, check_training_readiness
from shiro_mlops.pipelines.cold_start import ColdStartStage, read_cold_start
from shiro_mlops.pipelines.forecast_track_record import FORECAST_TRACK_RECORD_CRON
from shiro_mlops.pipelines.on_prem_backup import BACKUP_BUCKET_TAG, ON_PREM_BACKUP_JOB
from shiro_mlops.pipelines.schedules import (
    CWA_INGESTION_ASSETS,
    HOURLY_ACTUAL_LOAD_ASSET,
    TAIPOWER_REALTIME_SNAPSHOT_ASSETS,
)
from shiro_mlops.pipelines.serving_reconciler import reconcile_tasks
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    ImportState,
    LastImport,
    SourceImportRecord,
    read_import_records,
    read_last_import,
)

CLI_DESCRIPTION = (
    "Container smoke check: ingestion mode, last import, import states, schedule configuration, "
    "per-task readiness, forecast issuing, the load source constraint, and the last backup."
)

# 任務的訓練與監控只能讀 raw_taipower_load 資料表；執行下列資產即代表會讀快照表或呼叫外部 API。
FORBIDDEN_IN_LOAD_CONSUMERS = frozenset(
    (*TAIPOWER_REALTIME_SNAPSHOT_ASSETS, *CWA_INGESTION_ASSETS, HOURLY_ACTUAL_LOAD_ASSET)
)


IMAGE_DEPENDENCIES_CHECK = "image dependencies"
INGESTION_MODE_CHECK = "ingestion mode"
IMPORT_STATES_CHECK = "import states"
LAST_IMPORT_CHECK = "last import"
API_TIMEOUT_SECONDS = 10.0
LOAD_SOURCE_CHECK = "raw_taipower_load source constraint"
BACKUP_CHECK = "on-prem backup"
# SYNC(infra/terraform/data/onprem_notifications.tf): the backup alarm notifies after as long.
BACKUP_MAX_AGE = timedelta(hours=48)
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
    remaining fields say which ingestion mode registers it (every mode when ``None``) and
    how a registered schedule that is not running reports.
    """

    job_name: str
    cron_schedule: str | Sequence[str]
    execution_timezone: str | None
    only_in: IngestionMode | None = field(default=None, compare=False, repr=False)
    status_when_stopped: CheckStatus = field(default=CheckStatus.FAIL, compare=False, repr=False)
    turn_on_after: str | None = field(default=None, compare=False, repr=False)


# 擷取排程的固定契約；任務排程的期望值由任務設定推導（見 expected_schedules）。
EXPECTED_SCHEDULES: dict[str, ExpectedSchedule] = {
    "taipower_supply_demand_snapshot_schedule": ExpectedSchedule(
        "taipower_supply_demand_snapshot_job",
        "*/10 * * * *",
        TAIWAN_TZ,
        only_in=IngestionMode.DIRECT,
    ),
    "hourly_actual_load_schedule": ExpectedSchedule(
        "hourly_actual_load_job", "5 * * * *", TAIWAN_TZ
    ),
    "cwa_observation_ingestion_job_schedule": ExpectedSchedule(
        "cwa_observation_ingestion_job", "10 * * * *", TAIWAN_TZ, only_in=IngestionMode.DIRECT
    ),
    "cwa_forecast_ingestion_job_schedule": ExpectedSchedule(
        "cwa_forecast_ingestion_job", "40 * * * *", TAIWAN_TZ, only_in=IngestionMode.DIRECT
    ),
}


def issued_forecast_schedules(
    tasks: Tasks | None = None,
) -> dict[str, ExpectedSchedule]:
    """Issuing schedules of every opted-in task; names follow the task asset factory."""
    expected: dict[str, ExpectedSchedule] = {}
    for task in (tasks or deployed_tasks()).values():
        if not task.downstream.issued_forecast:
            continue
        names = TaskPipelineNames(task.task_id)
        expected[names.issued_forecast_schedule] = ExpectedSchedule(
            names.issued_forecast_job,
            f"{ISSUE_MINUTE} * * * *",
            TAIWAN_TZ,
            # WHY-NOT(status_when_stopped): 冷啟動期間刻意停用、有現役模型後才開啟，停用不算 FAIL；
            # 但未開啟的每一小時都不會留下已發布預報且無法回補，所以回報 WAIT 讓 --require-ready 擋下。
            status_when_stopped=CheckStatus.WAIT,
            turn_on_after="a model serves",
        )
    return expected


def forecast_track_record_schedules(
    tasks: Tasks | None = None,
) -> dict[str, ExpectedSchedule]:
    """Track-record schedules of every opted-in task; names follow the task asset factory."""
    expected: dict[str, ExpectedSchedule] = {}
    for task in (tasks or deployed_tasks()).values():
        if not task.downstream.issued_forecast:
            continue
        names = TaskPipelineNames(task.task_id)
        expected[names.forecast_track_record_schedule] = ExpectedSchedule(
            names.forecast_track_record_job,
            FORECAST_TRACK_RECORD_CRON,
            TAIWAN_TZ,
            # WHY-NOT(status_when_stopped): 彙整不依賴模型，尚無已發布預報時照常產出 0 天，
            # 冷啟動時就與擷取排程一起開啟，所以停用是部署錯誤，不比照發布排程回報 WAIT。
            status_when_stopped=CheckStatus.FAIL,
        )
    return expected


# SYNC(src/shiro_mlops/pipelines/forecast_view_export.py, docs/reference/dagster-schedules.md): 排程名稱、
# job 與 cron 三處一起修改（文件第 8 項）
FORECAST_VIEW_EXPORT_SCHEDULE = ExpectedSchedule(
    "forecast_view_export_job",
    "35 * * * *",
    TAIWAN_TZ,
    # WHY-NOT(status_when_stopped): 匯出不依賴模型，尚無已發布預報時照常寫出空狀態，
    # 冷啟動時就與預報實績排程一起開啟，所以停用是部署錯誤，不比照發布排程回報 WAIT。
    status_when_stopped=CheckStatus.FAIL,
)


FORECAST_VIEW_EXPORT_SCHEDULES: dict[str, ExpectedSchedule] = {
    "forecast_view_export_schedule": FORECAST_VIEW_EXPORT_SCHEDULE,
}


def forecast_view_export_schedules(
    tasks: Tasks | None = None,
) -> dict[str, ExpectedSchedule]:
    """The export schedule, only when a task names the Forecast View."""
    if not any(task.downstream.forecast_view for task in (tasks or deployed_tasks()).values()):
        return {}
    return FORECAST_VIEW_EXPORT_SCHEDULES


# SYNC(src/shiro_mlops/pipelines/platform_model_cleanup.py, docs/reference/dagster-schedules.md): 排程名稱、
# job 與 cron 三處一起修改（文件第 13 項）
PLATFORM_MODEL_CLEANUP_SCHEDULES: dict[str, ExpectedSchedule] = {
    "platform_model_cleanup_schedule": ExpectedSchedule(
        "platform_model_cleanup_job",
        "50 3 * * *",
        TAIWAN_TZ,
        # WHY-NOT(status_when_stopped): 清理不依賴模型，沒有平台模型時什麼都不刪，
        # 冷啟動時就與擷取排程一起開啟，所以停用是部署錯誤。
        status_when_stopped=CheckStatus.FAIL,
    ),
}


# SYNC(src/shiro_mlops/pipelines/on_prem_backup.py, docs/reference/dagster-schedules.md): 排程名稱、
# job 與 cron 三處一起修改（文件第 14 項）
ON_PREM_BACKUP_SCHEDULES: dict[str, ExpectedSchedule] = {
    "on_prem_backup_schedule": ExpectedSchedule(
        "on_prem_backup_job",
        "45 4 * * *",
        TAIWAN_TZ,
        # WHY-NOT(status_when_stopped): 沒有設定備份 bucket 時排程照常開啟、每次 tick 略過，
        # 所以停用是部署錯誤；否則日後設定了 bucket，備份仍不會執行。
        status_when_stopped=CheckStatus.FAIL,
    ),
}


# WHY-NOT(_MODEL_STATUS): 還沒有現役模型的階段都是正常的等待，判 FAIL 會讓 make host-update 在有結果勝出
# 之前每次都記為失敗；只有現役模型的成品遺失才是故障。
_MODEL_STATUS = {
    ColdStartStage.SERVING: CheckStatus.PASS,
    ColdStartStage.SERVING_MODEL_NOT_STORED: CheckStatus.FAIL,
    ColdStartStage.AWAITING_ACTIVATION: CheckStatus.WAIT,
    ColdStartStage.BLOCKED_BY_LEGACY_ROWS: CheckStatus.WAIT,
    ColdStartStage.ACCUMULATING: CheckStatus.WAIT,
    ColdStartStage.AWAITING_GATE_WINNER: CheckStatus.WAIT,
    ColdStartStage.AWAITING_FIRST_TRAINING: CheckStatus.WAIT,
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
        check_ingestion_mode(),
        *check_import_states(deployment),
        *check_schedule_configuration(deployment.defs, running, tasks),
        *check_load_consumer_boundaries(deployment.defs, tasks),
        *check_downstream_readiness(deployment, tasks),
        *check_desired_states(deployment, tasks),
        *check_issued_forecast_ticks(deployment),
        check_load_source_constraint(deployment),
        check_backup(deployment),
    ]


_INGESTION_MODE_DETAIL = {
    IngestionMode.DIRECT: (
        "RAW_RESPONSES_S3_BUCKET is empty, so the ingestion schedules fetch from the external sources"
    ),
    IngestionMode.S3_IMPORT: (
        "RAW_RESPONSES_S3_BUCKET is set, so only the import writes ingested data and no "
        "ingestion schedule is expected"
    ),
}


def check_ingestion_mode() -> CheckResult:
    """Which ingestion mode the expected schedules below follow; every mode passes."""
    mode = settings.ingestion_mode
    return CheckResult(
        INGESTION_MODE_CHECK, CheckStatus.PASS, f"{mode}; {_INGESTION_MODE_DETAIL[mode]}"
    )


def check_import_states(deployment: Deployment) -> list[CheckResult]:
    """How the last import ended, then each source's import state, as the database holds them;
    one pass where nothing imports."""
    if not settings.raw_import_enabled:
        return [
            CheckResult(
                IMPORT_STATES_CHECK,
                CheckStatus.PASS,
                "not enabled: this stack does not import raw responses",
            )
        ]
    try:
        last = read_last_import(deployment.repository.engine)
        records = read_import_records(deployment.repository.engine)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return [
            CheckResult(
                IMPORT_STATES_CHECK,
                CheckStatus.FAIL,
                f"Cannot read the import states: {_summarize(error)}",
            )
        ]
    return [_check_last_import(last), *(_check_import_state(r) for r in records.values())]


def _check_last_import(last: LastImport | None) -> CheckResult:
    """One that failed waits even if every source reads verified: it may not have judged any."""
    if last is None:
        return CheckResult(LAST_IMPORT_CHECK, CheckStatus.WAIT, "no import recorded")
    ended = f"{last.outcome}; ended {last.ended_at.isoformat()}"
    if last.outcome is AttemptOutcome.COMPLETED:
        return CheckResult(LAST_IMPORT_CHECK, CheckStatus.PASS, ended)
    return CheckResult(
        LAST_IMPORT_CHECK,
        CheckStatus.WAIT,
        f"{ended}; {last.error}; the source states may be what earlier imports left",
    )


def _check_import_state(record: SourceImportRecord) -> CheckResult:
    """A source that is not verified waits: importing late loses no data and may still recover."""
    name = f"import {record.source_id}"
    status = record.status
    if status is None:
        return CheckResult(name, CheckStatus.WAIT, "never imported")
    verified = "never verified"
    if status.last_verified_at is not None:
        verified = f"last verified {status.last_verified_at.isoformat()}"
    error = "no error recorded"
    if status.last_error is not None:
        error = f"last error {status.last_error.kind} at {status.last_error.at.isoformat()}"
    return CheckResult(
        name,
        CheckStatus.PASS if status.state is ImportState.VERIFIED else CheckStatus.WAIT,
        f"{status.state}; {verified}; {error}; {status.unparseable_count} unparseable object(s)",
    )


def expected_schedules(tasks: Tasks | None = None) -> dict[str, ExpectedSchedule]:
    """The current ingestion mode's ingestion schedules, plus derivation, issuing, track record, export, cleanup and backup schedules from docs/reference/dagster-schedules.md plus each checked task's monitoring schedule and, where the platform trains it, its training schedule."""
    expected = {
        **EXPECTED_SCHEDULES,
        **issued_forecast_schedules(),
        **forecast_track_record_schedules(),
        **forecast_view_export_schedules(),
        **PLATFORM_MODEL_CLEANUP_SCHEDULES,
        **ON_PREM_BACKUP_SCHEDULES,
    }
    for task in (tasks or deployed_tasks()).values():
        names = TaskPipelineNames(task.task_id)
        if task.training is not None:
            expected[names.training_schedule] = ExpectedSchedule(
                names.training_job, task.training.schedule, TAIWAN_TZ
            )
        expected[names.monitoring_schedule] = ExpectedSchedule(
            names.monitoring_job, task.schedule.monitoring, TAIWAN_TZ
        )
    mode = settings.ingestion_mode
    return {
        name: schedule for name, schedule in expected.items() if schedule.only_in in (None, mode)
    }


def _model_versions(deployment: Deployment) -> ModelVersions:
    """The model versions of the deployment; the check moves no model of the earlier layout."""
    return open_model_versions(
        deployment.repository.engine,
        models_root=settings.models_dir,
        handoffs_root=settings.handoffs_dir,
        serving_dir=settings.serving_dir,
    )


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


# WHY-NOT(_DESIRED_STATUS): 期望未生效（被拒）判 FAIL；尚待 reconciler 下一次核對或尚無平台模型時判 WAIT。
_DESIRED_STATUS = {
    ReconcileOutcome.IN_EFFECT: CheckStatus.PASS,
    ReconcileOutcome.ACTIVATED: CheckStatus.PASS,
    ReconcileOutcome.PENDING: CheckStatus.WAIT,
    ReconcileOutcome.NOTHING_TO_SERVE: CheckStatus.WAIT,
    ReconcileOutcome.REJECTED: CheckStatus.FAIL,
}


def check_desired_states(deployment: Deployment, tasks: Tasks | None = None) -> list[CheckResult]:
    """Per task: whether ``serving/<task_id>.toml`` is in effect, as the reconciler would decide now.

    A rejected desired state fails with the reconciler's ``reconcile-`` code; nothing
    is written.
    """
    checked = tasks or deployed_tasks()
    try:
        results = reconcile_tasks(_model_versions(deployment), checked, write=False)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return [
            CheckResult(
                f"{task_id} desired state",
                CheckStatus.FAIL,
                f"Cannot reconcile serving/{task_id}.toml: {_summarize(error)}",
            )
            for task_id in sorted(checked)
        ]
    return [
        CheckResult(
            f"{result.task_id} desired state",
            _DESIRED_STATUS[result.outcome],
            result.summary().removeprefix(f"{result.task_id}: "),
        )
        for result in results
    ]


TaskReadiness = Callable[[str], Mapping[str, Any]]
"""The JSON body of the API's ``/tasks/{task_id}/ready``, whatever its status code."""


def api_task_readiness(base_url: str) -> TaskReadiness:
    """Read ``/tasks/{task_id}/ready`` from the API at ``base_url``; a 503 still has its body."""

    def readiness(task_id: str) -> Mapping[str, Any]:
        url = f"{base_url.rstrip('/')}/tasks/{task_id}/ready"
        try:
            with urlopen(url, timeout=API_TIMEOUT_SECONDS) as response:
                body = response.read()
        except HTTPError as error:
            if error.code != 503:
                raise
            body = error.read()
        parsed: Mapping[str, Any] = json.loads(body)
        return parsed

    return readiness


def check_serving_models(
    deployment: Deployment, tasks: Tasks | None = None, *, readiness: TaskReadiness
) -> list[CheckResult]:
    """Per task: whether the API serves the model the newest activation names.

    The API reports ``serving_sha`` on its readiness check. An activation it has not
    tried to load yet waits for its next poll; one whose load failed fails with the
    reason from ``model_load``.
    """
    models = _model_versions(deployment)
    loads = ModelLoadStore(deployment.repository.engine)
    results = []
    for task_id in sorted(tasks or deployed_tasks()):
        name = f"{task_id} serving model"
        try:
            latest = models.serving_activation(task_id)
            serving = readiness(task_id).get("serving_sha")
            status, detail = _serving_model(latest, serving, loads)
        except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
            status = CheckStatus.FAIL
            detail = (
                "Cannot compare the API's serving model with the newest activation: "
                f"{_summarize(error)}"
            )
        results.append(CheckResult(name, status, detail))
    return results


def _serving_model(
    latest: RecordedActivation | None, serving: str | None, loads: ModelLoadStore
) -> tuple[CheckStatus, str]:
    if latest is None:
        if serving is None:
            return CheckStatus.WAIT, "no activation yet, and the API serves no model"
        return CheckStatus.FAIL, f"the API serves {serving}, but no activation names a model"
    if serving == latest.model_sha256:
        return CheckStatus.PASS, f"the API serves {serving}, as activation {latest.id} names"
    behind = (
        f"the API serves {serving or 'no model'}; activation {latest.id} names "
        f"{latest.model_sha256}, which"
    )
    attempts = [
        recorded.load
        for recorded in loads.history(latest.activation.task_id)
        if recorded.load.activation_id == latest.id
    ]
    if not attempts:
        return CheckStatus.WAIT, f"{behind} the API has not tried to load yet"
    return CheckStatus.FAIL, f"{behind} failed to load: {attempts[-1].reason}"


def check_issued_forecast_ticks(deployment: Deployment) -> list[CheckResult]:
    """What the next issuing tick does, for example skipping until a model serves."""
    return [_check_tick(deployment, name) for name in issued_forecast_schedules()]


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


def check_backup(deployment: Deployment) -> CheckResult:
    """Whether the last successful backup is recent, read from the Dagster run records, never S3.

    Its age counts from the run's start: the dump holds no later data. A stack without a
    backup bucket passes, also under ``--require-ready``.
    """
    bucket = settings.BACKUP_S3_BUCKET
    if not bucket:
        return CheckResult(
            BACKUP_CHECK,
            CheckStatus.PASS,
            "not configured: BACKUP_S3_BUCKET is empty, so nothing is backed up",
        )
    records = deployment.instance.get_run_records(
        RunsFilter(
            job_name=ON_PREM_BACKUP_JOB,
            statuses=[DagsterRunStatus.SUCCESS],
            tags={BACKUP_BUCKET_TAG: bucket},
        ),
        limit=1,
    )
    if not records or records[0].start_time is None:
        return CheckResult(
            BACKUP_CHECK,
            CheckStatus.FAIL,
            f"no successful backup recorded; run 'make backup' and see {ON_PREM_BACKUP_JOB}'s runs",
        )
    started_at = datetime.fromtimestamp(records[0].start_time, ZoneInfo(TAIWAN_TZ))
    age = deployment.now - started_at.replace(tzinfo=None)
    detail = (
        f"last successful backup started {started_at:%Y-%m-%dT%H:%M:%S}, {_to_the_second(age)} ago"
    )
    if age > BACKUP_MAX_AGE:
        return CheckResult(
            BACKUP_CHECK,
            CheckStatus.FAIL,
            f"{detail} (> {BACKUP_MAX_AGE}); see {ON_PREM_BACKUP_JOB}'s runs",
        )
    return CheckResult(BACKUP_CHECK, CheckStatus.PASS, detail)


def _to_the_second(age: timedelta) -> timedelta:
    return timedelta(seconds=int(age.total_seconds()))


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


def check_image_dependencies() -> CheckResult:
    """The worktree locks the production dependencies the image installed, as startup requires."""
    try:
        verify_image_dependencies(settings.REPO_ROOT, settings.IMAGE_DEPENDENCIES_SHA256_FILE)
    except ImageDependenciesMismatchError as error:
        return CheckResult(IMAGE_DEPENDENCIES_CHECK, CheckStatus.FAIL, str(error))
    return CheckResult(
        IMAGE_DEPENDENCIES_CHECK, CheckStatus.PASS, "worktree matches the image's dependencies"
    )


def main(argv: list[str] | None = None) -> int:
    image = check_image_dependencies()
    if image.status is CheckStatus.FAIL:
        # WHY-NOT(format_report): 載入 definitions 時同一項檢查會拋例外，所以在載入前回報並結束。
        print(format_report([image]))
        return 1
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
            "Check only this task, plus the ingestion mode, the import states, the shared "
            "ingestion, issuing, track record and export schedules, the load source constraint "
            "and the last backup."
        ),
    )
    args = parser.parse_args(argv)

    from shiro_mlops.pipelines.definitions import defs

    now = taiwan_now().to_pydatetime()
    with DagsterInstance.get() as instance:
        deployment = Deployment(defs, TimeSeriesRepository(auto_init=False), instance, now)
        tasks = None if args.task is None else {args.task: deployed_task(args.task)}
        results = [
            image,
            *run_smoke_check(deployment, task_id=args.task),
            *check_serving_models(
                deployment, tasks, readiness=api_task_readiness(settings.API_BASE_URL)
            ),
        ]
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
    """Which asset of each task job reads the raw_taipower_load table; a task without ``[training]`` has no training job."""
    jobs: dict[str, str] = {}
    for task_id, task in (tasks or deployed_tasks()).items():
        names = TaskPipelineNames(task_id)
        if task.training is not None:
            jobs[names.training_job] = names.features
        jobs[names.monitoring_job] = names.monitoring
    return jobs


def _check_task_readiness(deployment: Deployment, task: TaskDefinition) -> list[CheckResult]:
    if task.training is None:
        return _check_pinned_only_readiness(deployment, task)
    names = TaskPipelineNames(task.task_id)
    accumulation, freshness = _readiness_check_names(task)
    model_check = f"{task.task_id} model"
    ticks = (names.training_schedule, names.monitoring_schedule)
    runtime = TaskRuntime.from_composition_root(deployment.repository)
    try:
        readiness = check_training_readiness(task, runtime)
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return _unreadable_load(error, (accumulation, freshness, model_check), ticks)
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


def _check_pinned_only_readiness(deployment: Deployment, task: TaskDefinition) -> list[CheckResult]:
    """A task without ``[training]`` has no accumulation minimum, cold-start stage or training schedule."""
    _, freshness = _readiness_check_names(task)
    tick = TaskPipelineNames(task.task_id).monitoring_schedule
    load = TaskRuntime.from_composition_root(deployment.repository).hourly_actual_load
    try:
        latest_hour = load.accumulation(subject=task.subject).latest_hour
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return _unreadable_load(error, (freshness,), (tick,))
    return [
        _check_load_freshness(task, latest_hour, deployment.now),
        _check_tick(deployment, tick),
    ]


def _unreadable_load(
    error: Exception, checks: tuple[str, ...], ticks: tuple[str, ...]
) -> list[CheckResult]:
    """Fail every check and tick of a task whose load cannot be read."""
    detail = f"Cannot read raw_taipower_load: {_summarize(error)}"
    names = (*checks, *(f"tick {tick}" for tick in ticks))
    return [CheckResult(name, CheckStatus.FAIL, detail) for name in names]


def _check_model(
    deployment: Deployment,
    task: TaskDefinition,
    readiness: TrainingLoadReadiness,
    check_name: str,
) -> CheckResult:
    """The cold-start stage; a serving model that is not stored fails without --require-ready."""
    try:
        cold_start = read_cold_start(
            task.task_id, readiness=readiness, models=_model_versions(deployment)
        )
    except Exception as error:  # WHY-NOT(Exception): 以失敗檢查回報原因，不中斷其餘檢查
        return CheckResult(
            check_name,
            CheckStatus.FAIL,
            f"Cannot read the platform records or the model store: {_summarize(error)}",
        )
    return CheckResult(
        check_name,
        _MODEL_STATUS[cold_start.stage],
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
    max_lag_hours = task.stale_anchor_max_lag_hours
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
