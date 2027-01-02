"""Offline tests for the container smoke check of schedules and downstream readiness."""

import gc
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from dagster import (
    AssetSelection,
    DagsterInstance,
    Definitions,
    ScheduleDefinition,
    define_asset_job,
)
from sqlalchemy import create_engine, text

from shiro_mlops.core.config import IngestionMode, settings
from shiro_mlops.data.gate_verdict_store import Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.pipelines.definitions import all_assets, build_definitions, defs
from shiro_mlops.pipelines.smoke_check import (
    EXPECTED_SCHEDULES,
    ON_PREM_BACKUP_SCHEDULES,
    PLATFORM_MODEL_CLEANUP_SCHEDULES,
    CheckResult,
    CheckStatus,
    Deployment,
    check_downstream_readiness,
    check_import_states,
    check_load_consumer_boundaries,
    check_load_source_constraint,
    check_schedule_configuration,
    exit_code,
    expected_schedules,
    forecast_track_record_schedules,
    forecast_view_export_schedules,
    format_report,
    issued_forecast_schedules,
    main,
    run_smoke_check,
    running_schedule_names,
)
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipelines
from shiro_mlops.raw_import.run_start import import_at_run_start
from shiro_mlops.raw_import.status import (
    LAST_OUTCOME_TABLE,
    AttemptOutcome,
    ImportState,
    ImportStatus,
    LastImport,
    keep_last_import,
)
from tests.conftest import TEST_MIN_LOAD_HOURS
from tests.helpers import (
    ModelHost,
    derived_hourly_load,
    install_model_double,
    make_model_store_unreadable,
    override_task_policies,
    record_verdict,
    unactivated_model_double,
    write_derived_load,
)
from tests.import_states import (
    EVERY_STATE,
    FAILING_IMPORTS,
    SECRETS,
    import_every_source,
    import_status,
    record_states,
)
from tests.raw_import_objects import (
    OBSERVATIONS,
    SOURCES,
    T0,
    UNITS,
    objects_holding,
    one_object_of_every_source,
    refuse_rows,
)

# 監控與發布排程的 tick 讀 DATA_DIR 下的模型目錄；隔離後主機上的 data/models 不會影響判定。
pytestmark = pytest.mark.usefixtures("isolated_models_dir")

NOW = datetime(2026, 9, 27, 0, 30)
ISSUED_SCHEDULE = "dynamic_horizon_forecast__issued_forecast_schedule"
# 全新部署上發布排程停用（WAIT）且 tick 因尚無模型略過（WAIT）。
ISSUED_WAITS = 2
TRACK_RECORD_SCHEDULE = "dynamic_horizon_forecast__forecast_track_record_schedule"
EXPORT_SCHEDULE = "forecast_view_export_schedule"
# 擷取、預報實績、匯出、平台模型清理與備份排程停用時皆為 FAIL；冷啟動時一起開啟。
ALWAYS_ON_SCHEDULES = (
    len(EXPECTED_SCHEDULES)
    + len(forecast_track_record_schedules())
    + len(forecast_view_export_schedules())
    + len(PLATFORM_MODEL_CLEANUP_SCHEDULES)
    + len(ON_PREM_BACKUP_SCHEDULES)
)
ALL_SCHEDULES = frozenset(schedule.name for schedule in defs.schedules)
LOAD_SOURCE_CHECK = "raw_taipower_load source constraint"


def _statuses(results) -> dict[str, CheckStatus]:
    return {result.name: result.status for result in results}


def test_registered_and_running_schedules_pass() -> None:
    results = check_schedule_configuration(defs, running=ALL_SCHEDULES)

    assert results
    assert {result.status for result in results} == {CheckStatus.PASS}


def test_stopped_schedule_fails_with_instruction() -> None:
    running = ALL_SCHEDULES - {"hourly_actual_load_schedule"}

    results = check_schedule_configuration(defs, running=running)

    failed = [result for result in results if result.status is CheckStatus.FAIL]
    assert [result.name for result in failed] == ["schedule hourly_actual_load_schedule"]
    assert "not running" in failed[0].detail


DIRECT_INGESTION_SCHEDULES = {
    "taipower_supply_demand_snapshot_schedule",
    "cwa_observation_ingestion_job_schedule",
    "cwa_forecast_ingestion_job_schedule",
}


def test_direct_ingestion_fails_for_each_stopped_ingestion_schedule() -> None:
    results = check_schedule_configuration(defs, running=ALL_SCHEDULES - DIRECT_INGESTION_SCHEDULES)

    failed = {result.name for result in results if result.status is CheckStatus.FAIL}
    assert failed == {f"schedule {name}" for name in DIRECT_INGESTION_SCHEDULES}


@pytest.mark.usefixtures("s3_import_mode")
def test_s3_import_expects_the_derivation_schedule_but_no_ingestion_schedule() -> None:
    """After the cutover those schedules are gone; the smoke check must not fail or wait for them."""
    definitions = build_definitions(IngestionMode.S3_IMPORT)

    results = check_schedule_configuration(
        definitions, running=ALL_SCHEDULES - DIRECT_INGESTION_SCHEDULES
    )

    statuses = _statuses(results)
    assert not statuses.keys() & {f"schedule {name}" for name in DIRECT_INGESTION_SCHEDULES}
    assert statuses["schedule hourly_actual_load_schedule"] is CheckStatus.PASS
    assert set(statuses.values()) == {CheckStatus.PASS}


def test_schedule_cron_drift_and_missing_registration_fail() -> None:
    job = define_asset_job("dynamic_horizon_forecast__training_job", selection=AssetSelection.all())
    drifted = Definitions(
        assets=all_assets,
        jobs=[job],
        schedules=[
            ScheduleDefinition(
                name="dynamic_horizon_forecast__training_schedule",
                job=job,
                cron_schedule="0 16 * * *",
            )
        ],
    )

    statuses = _statuses(check_schedule_configuration(drifted, running=ALL_SCHEDULES))

    assert statuses["schedule dynamic_horizon_forecast__training_schedule"] is CheckStatus.FAIL
    assert statuses["schedule hourly_actual_load_schedule"] is CheckStatus.FAIL


def test_load_consumer_boundaries_pass_for_registered_jobs() -> None:
    results = check_load_consumer_boundaries(defs)

    assert _statuses(results) == {
        f"job {job}": CheckStatus.PASS
        for task_id in deployed_tasks()
        for job in (
            TaskPipelineNames(task_id).training_job,
            TaskPipelineNames(task_id).monitoring_job,
        )
    }


def test_training_job_selecting_snapshot_or_derivation_assets_fails() -> None:
    leaky = Definitions(
        assets=all_assets,
        resources=defs.resources,
        jobs=[
            define_asset_job(
                "dynamic_horizon_forecast__training_job", selection=AssetSelection.all()
            ),
            define_asset_job(
                "dynamic_horizon_forecast__monitoring_job",
                selection=AssetSelection.assets("dynamic_horizon_forecast__features"),
            ),
        ],
    )

    results = {result.name: result for result in check_load_consumer_boundaries(leaky)}

    assert results["job dynamic_horizon_forecast__training_job"].status is CheckStatus.FAIL
    assert (
        "raw_taipower_regional_supply_demand_snapshot"
        in results["job dynamic_horizon_forecast__training_job"].detail
    )
    assert results["job dynamic_horizon_forecast__monitoring_job"].status is CheckStatus.FAIL
    assert (
        "missing dynamic_horizon_forecast__monitoring"
        in results["job dynamic_horizon_forecast__monitoring_job"].detail
    )


def test_cold_start_reports_waiting_readiness_without_failing(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(10, datetime(2026, 9, 26, 23, 0)))

    results = check_downstream_readiness(Deployment(defs, test_repo, dagster_instance, NOW))

    statuses = _statuses(results)
    assert statuses == {
        name: status
        for task_id in deployed_tasks()
        for name, status in {
            f"{task_id} load accumulation": CheckStatus.WAIT,
            f"{task_id} load freshness": CheckStatus.PASS,
            f"{task_id} model": CheckStatus.WAIT,
            f"tick {TaskPipelineNames(task_id).training_schedule}": CheckStatus.WAIT,
            f"tick {TaskPipelineNames(task_id).monitoring_schedule}": CheckStatus.PASS,
        }.items()
    }
    accumulation = next(
        result for result in results if result.name == "dynamic_horizon_forecast load accumulation"
    )
    assert "10 valid hourly observations; 24 required" in accumulation.detail
    assert exit_code(results, require_ready=False) == 0
    assert exit_code(results, require_ready=True) == 1


def test_recovered_stack_reports_both_ticks_triggering(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_host: ModelHost
) -> None:
    write_derived_load(
        test_repo.engine, derived_hourly_load(min_hours, datetime(2026, 9, 26, 23, 0))
    )
    for task_id in deployed_tasks():
        install_model_double(model_host, task_id)

    pipelines = build_task_pipelines(deployed_tasks())
    refreshed = Definitions(
        assets=all_assets,
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        schedules=[schedule for pipeline in pipelines for schedule in pipeline.schedules],
        resources=defs.resources,
    )
    results = check_downstream_readiness(Deployment(refreshed, test_repo, dagster_instance, NOW))

    assert {result.status for result in results} == {CheckStatus.PASS}, [
        (result.name, result.detail) for result in results if result.status is not CheckStatus.PASS
    ]
    assert exit_code(results, require_ready=True) == 0


def test_stalled_accumulation_fails(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    """A derived-load anchor older than the configured lag signals stalled ingestion or derivation."""
    write_derived_load(
        test_repo.engine, derived_hourly_load(min_hours, datetime(2026, 9, 26, 20, 0))
    )

    results = check_downstream_readiness(Deployment(defs, test_repo, dagster_instance, NOW))

    assert _statuses(results)["dynamic_horizon_forecast load freshness"] is CheckStatus.FAIL
    assert exit_code(results, require_ready=False) == 1


def test_unreachable_store_fails_instead_of_raising(dagster_instance, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'missing' / 'database.db'}")
    unreachable = TimeSeriesRepository(engine=engine, auto_init=False)

    try:
        results = check_downstream_readiness(Deployment(defs, unreachable, dagster_instance, NOW))
    finally:
        engine.dispose()

    assert {result.status for result in results} == {CheckStatus.FAIL}
    assert "unable to open database file" in results[0].detail


def test_fresh_instance_has_no_running_schedules(dagster_instance: DagsterInstance) -> None:
    assert running_schedule_names(dagster_instance) == frozenset()


def test_full_run_on_fresh_deployment_flags_stopped_schedules_and_waiting_readiness(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    results = run_smoke_check(Deployment(defs, test_repo, dagster_instance, NOW))

    report = format_report(results)

    assert "[FAIL] schedule dynamic_horizon_forecast__training_schedule" in report
    assert "[PASS] job dynamic_horizon_forecast__training_job" in report
    assert "[WAIT] dynamic_horizon_forecast load accumulation" in report
    assert f"[WAIT] schedule {ISSUED_SCHEDULE}" in report
    assert f"[FAIL] schedule {TRACK_RECORD_SCHEDULE}" in report
    assert f"[FAIL] schedule {EXPORT_SCHEDULE}" in report
    assert "[WAIT] dynamic_horizon_forecast desired state: nothing to serve" in report
    assert f"[PASS] {LOAD_SOURCE_CHECK}" in report
    # 每個任務：兩個 job 與監控 tick 通過、累積／模型／訓練 tick／期望狀態等待、新鮮度通過、兩個排程未啟動；
    # 發布排程停用與其 tick 各等待一項；擷取、預報實績、匯出、清理與備份排程未啟動；擷取模式、
    # 未啟用匯入、source 約束與未設定的備份通過。
    tasks = len(deployed_tasks())
    passed = 3 * tasks + 4
    failed = ALWAYS_ON_SCHEDULES + 2 * tasks
    waiting = 5 * tasks + ISSUED_WAITS
    assert report.splitlines()[-1] == f"Summary: {passed} pass, {waiting} wait, {failed} fail"
    assert exit_code(results, require_ready=False) == 1


def _scoped_definitions(*, issuing: bool = True) -> Definitions:
    pipelines = build_task_pipelines(deployed_tasks())
    jobs = [job for pipeline in pipelines for job in pipeline.jobs]
    schedules = [schedule for pipeline in pipelines for schedule in pipeline.schedules]
    if not issuing:
        jobs = [job for job in jobs if not job.name.endswith("__issued_forecast_job")]
        schedules = [
            schedule
            for schedule in schedules
            if not schedule.name.endswith("__issued_forecast_schedule")
        ]
    jobs = [job for job in jobs if not job.name.endswith("__forecast_track_record_job")]
    schedules = [
        schedule
        for schedule in schedules
        if not schedule.name.endswith("__forecast_track_record_schedule")
    ]
    return Definitions(
        assets=all_assets,
        jobs=jobs,
        schedules=schedules,
        resources=defs.resources,
    )


def test_task_scope_is_ready_while_another_task_still_accumulates(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    monkeypatch: pytest.MonkeyPatch,
    model_host: ModelHost,
) -> None:
    """M6 acceptance: one task ready must not be blocked by another task's higher threshold."""
    override_task_policies(
        monkeypatch, DYNAMIC_HORIZON_FORECAST, min_training_hours=TEST_MIN_LOAD_HOURS
    )
    write_derived_load(
        test_repo.engine, derived_hourly_load(TEST_MIN_LOAD_HOURS, datetime(2026, 9, 26, 23, 0))
    )
    install_model_double(model_host)
    deployment = Deployment(_scoped_definitions(), test_repo, dagster_instance, NOW)
    scope = {DYNAMIC_HORIZON_FORECAST: deployed_task(DYNAMIC_HORIZON_FORECAST)}

    scoped = check_downstream_readiness(deployment, scope)
    everything = check_downstream_readiness(deployment)

    assert {result.status for result in scoped} == {CheckStatus.PASS}
    assert exit_code(scoped, require_ready=True) == 0
    assert exit_code(everything, require_ready=True) == 1


def test_task_scope_keeps_ingestion_schedules_and_drops_other_tasks() -> None:
    other_tasks = set(deployed_tasks()) - {DYNAMIC_HORIZON_FORECAST}
    scope = {DYNAMIC_HORIZON_FORECAST: deployed_task(DYNAMIC_HORIZON_FORECAST)}
    names = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)

    schedules = check_schedule_configuration(defs, running=ALL_SCHEDULES, tasks=scope)
    jobs = check_load_consumer_boundaries(defs, tasks=scope)

    assert [result.name for result in schedules] == [
        *(f"schedule {name}" for name in EXPECTED_SCHEDULES),
        *(f"schedule {name}" for name in issued_forecast_schedules()),
        *(f"schedule {name}" for name in forecast_track_record_schedules()),
        *(f"schedule {name}" for name in forecast_view_export_schedules()),
        *(f"schedule {name}" for name in PLATFORM_MODEL_CLEANUP_SCHEDULES),
        *(f"schedule {name}" for name in ON_PREM_BACKUP_SCHEDULES),
        f"schedule {names.training_schedule}",
        f"schedule {names.monitoring_schedule}",
    ]
    assert [result.name for result in jobs] == [
        f"job {names.training_job}",
        f"job {names.monitoring_job}",
    ]
    assert other_tasks, "scope test needs more than one deployed task"


def test_full_run_scoped_to_one_task_reports_only_that_task(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    results = run_smoke_check(
        Deployment(defs, test_repo, dagster_instance, NOW), task_id=DYNAMIC_HORIZON_FORECAST
    )

    report = format_report(results)
    for task_id in set(deployed_tasks()) - {DYNAMIC_HORIZON_FORECAST}:
        assert task_id not in report
    assert f"schedule {ISSUED_SCHEDULE}" in report
    assert f"[FAIL] schedule {TRACK_RECORD_SCHEDULE}" in report
    assert f"[FAIL] schedule {EXPORT_SCHEDULE}" in report
    assert f"[PASS] {LOAD_SOURCE_CHECK}" in report
    failed = ALWAYS_ON_SCHEDULES + 2
    assert report.splitlines()[-1] == f"Summary: 7 pass, {5 + ISSUED_WAITS} wait, {failed} fail"


@pytest.mark.parametrize("task_id", [None, DYNAMIC_HORIZON_FORECAST])
@pytest.mark.parametrize(
    ("bucket", "mode"),
    [("", IngestionMode.DIRECT), ("raw-responses-bucket", IngestionMode.S3_IMPORT)],
)
def test_every_run_reports_the_ingestion_mode(
    bucket: str,
    mode: IngestionMode,
    task_id: str | None,
    test_repo: TimeSeriesRepository,
    dagster_instance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the mode needs no key, so the check passes without one."""
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", bucket)
    deployment = Deployment(build_definitions(mode), test_repo, dagster_instance, NOW)

    report = format_report(run_smoke_check(deployment, task_id=task_id))

    [line] = [line for line in report.splitlines() if "ingestion mode" in line]
    assert line.startswith(f"[PASS] ingestion mode: {mode}; ")


@pytest.mark.usefixtures("s3_import_mode")
def test_each_source_reports_its_import_state(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    record_states(test_repo.engine, EVERY_STATE)

    results = check_import_states(Deployment(defs, test_repo, dagster_instance, NOW))

    assert format_report(results).splitlines() == [
        "[WAIT] last import: no import recorded",
        "[WAIT] import taipower_supply_demand: never imported",
        "[PASS] import taipower_regional_supply_demand: verified; "
        "last verified 2026-12-20T09:05:00; no error recorded; 2 unparseable object(s)",
        "[PASS] import taipower_unit_generation: verified; "
        "last verified 2026-12-20T09:05:00; last error read_failed at 2026-12-20T08:05:00; "
        "0 unparseable object(s)",
        "[WAIT] import cwa_observation: unreachable; "
        "last verified 2026-12-20T09:05:00; last error listing_failed at 2026-12-20T10:05:00; "
        "0 unparseable object(s)",
        "[WAIT] import cwa_forecast_f_d0047_089: inconsistent; "
        "last verified 2026-12-20T09:05:00; last error object_changed at 2026-12-20T10:05:00; "
        "0 unparseable object(s)",
        "[WAIT] import cwa_forecast_f_d0047_091: unreachable; "
        "never verified; last error read_failed at 2026-12-20T10:05:00; 0 unparseable object(s)",
        "Summary: 2 pass, 5 wait, 0 fail",
    ]


@pytest.mark.usefixtures("s3_import_mode")
@pytest.mark.parametrize(
    "states",
    [
        {OBSERVATIONS: import_status(ImportState.UNREACHABLE)},
        {OBSERVATIONS: import_status(ImportState.INCONSISTENT)},
        {},
    ],
    ids=["unreachable", "inconsistent", "never imported"],
)
def test_an_unverified_source_waits_so_only_require_ready_fails(
    states: dict[str, ImportStatus], test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    verified = {} if not states else dict.fromkeys(SOURCES, import_status())
    record_states(test_repo.engine, verified | states)
    keep_last_import(test_repo.engine, LastImport(AttemptOutcome.COMPLETED, NOW, None))

    results = check_import_states(Deployment(defs, test_repo, dagster_instance, NOW))

    assert exit_code(results, require_ready=False) == 0
    assert exit_code(results, require_ready=True) == 1


@pytest.mark.usefixtures("s3_import_mode")
@pytest.mark.parametrize("how", FAILING_IMPORTS)
def test_a_failed_import_waits_until_one_completes_though_every_source_reads_verified(
    how: str, test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    fail, reason = FAILING_IMPORTS[how]
    deployment = Deployment(defs, test_repo, dagster_instance, NOW)
    import_every_source(test_repo.engine, datetime(2026, 12, 20, 9, 5))
    assert format_report(check_import_states(deployment)).startswith(
        "[PASS] last import: completed; ended 2026-12-20T09:05:00\n"
    )

    fail(test_repo.engine, datetime(2026, 12, 20, 10, 5))
    last, *sources = results = check_import_states(deployment)

    assert (last.name, last.status) == ("last import", CheckStatus.WAIT)
    assert last.detail.startswith("failed; ended 2026-12-20T10:05:00; ")
    assert reason in last.detail
    assert "the source states may be what earlier imports left" in last.detail
    assert [source.name for source in sources] == [f"import {source_id}" for source_id in SOURCES]
    assert {source.status for source in sources} == {CheckStatus.PASS}
    assert exit_code(results, require_ready=False) == 0
    assert exit_code(results, require_ready=True) == 1
    assert not [secret for secret in SECRETS if secret in format_report(results)]

    import_every_source(test_repo.engine, datetime(2026, 12, 20, 11, 5))
    last, *_ = results = check_import_states(deployment)

    assert last.detail == "completed; ended 2026-12-20T11:05:00"
    assert exit_code(results, require_ready=True) == 0


@pytest.mark.usefixtures("s3_import_mode")
def test_a_source_whose_rows_cannot_be_written_waits(
    test_repo: TimeSeriesRepository, dagster_instance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An import that keeps failing must not leave every source looking verified."""
    objects = one_object_of_every_source()
    import_at_run_start(
        test_repo.engine,
        reads=[OBSERVATIONS],
        full_comparison_day=None,
        objects=objects_holding(objects),
    )
    later = one_object_of_every_source(T0 + timedelta(minutes=10))
    [refused] = [obj for obj in later if obj.metadata.source == UNITS]
    refuse_rows(monkeypatch, refused)
    import_at_run_start(
        test_repo.engine,
        reads=[OBSERVATIONS],
        full_comparison_day=None,
        objects=objects_holding([*objects, *later]),
    )

    results = check_import_states(Deployment(defs, test_repo, dagster_instance, NOW))

    [waiting] = [result for result in results if result.status is not CheckStatus.PASS]
    assert (waiting.name, waiting.status) == (f"import {UNITS}", CheckStatus.WAIT)
    assert "inconsistent" in waiting.detail and "last error write_failed" in waiting.detail


def test_a_stack_that_does_not_import_passes_with_one_line(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    record_states(test_repo.engine, EVERY_STATE)
    keep_last_import(test_repo.engine, LastImport(AttemptOutcome.FAILED, NOW, "why it failed"))

    [result] = check_import_states(Deployment(defs, test_repo, dagster_instance, NOW))

    assert result.status is CheckStatus.PASS
    assert "not enabled" in result.detail
    assert exit_code([result], require_ready=True) == 0


@pytest.mark.usefixtures("s3_import_mode")
def test_unreadable_import_states_fail_instead_of_raising(dagster_instance, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'missing' / 'database.db'}")
    unreachable = TimeSeriesRepository(engine=engine, auto_init=False)

    try:
        [result] = check_import_states(Deployment(defs, unreachable, dagster_instance, NOW))
    finally:
        engine.dispose()

    assert result.status is CheckStatus.FAIL
    assert "unable to open database file" in result.detail


@pytest.mark.usefixtures("s3_import_mode")
def test_an_unreadable_last_import_fails_the_same_line(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    deployment = Deployment(defs, test_repo, dagster_instance, NOW)
    record_states(test_repo.engine, EVERY_STATE)
    with test_repo.engine.begin() as conn:
        conn.execute(text(f"DROP TABLE {LAST_OUTCOME_TABLE}"))

    [result] = check_import_states(deployment)

    assert (result.name, result.status) == ("import states", CheckStatus.FAIL)


@pytest.mark.usefixtures("s3_import_mode")
def test_every_run_reports_the_import_states_even_for_one_task(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    deployment = Deployment(
        build_definitions(IngestionMode.S3_IMPORT), test_repo, dagster_instance, NOW
    )

    for task_id in (None, DYNAMIC_HORIZON_FORECAST):
        names = [result.name for result in run_smoke_check(deployment, task_id=task_id)]
        first = names.index("last import")
        assert names[first + 1 : first + 1 + len(SOURCES)] == [
            f"import {source_id}" for source_id in SOURCES
        ]
        assert sum(name.startswith("import ") for name in names) == len(SOURCES)


def test_unknown_task_is_a_usage_error_listing_deployed_tasks(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["--task", "no_such_task"])

    assert exited.value.code == 2
    error = capsys.readouterr().err
    for task_id in deployed_tasks():
        assert task_id in error


def test_worktree_locking_other_dependencies_than_the_image_fails_before_other_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same check the API and Dagster run at startup, reported instead of raised."""
    recorded = tmp_path / "dependencies.sha256"
    recorded.write_text("0" * 64 + "\n", encoding="utf-8")
    monkeypatch.setattr(settings, "IMAGE_DEPENDENCIES_SHA256_FILE", recorded)

    assert main([]) == 1

    report = capsys.readouterr().out
    assert "[FAIL] image dependencies" in report
    assert "Rebuild the image" in report
    assert report.splitlines()[-1] == "Summary: 0 pass, 0 wait, 1 fail"


def test_issued_forecast_schedules_are_derived_from_opted_in_tasks() -> None:
    expected = expected_schedules()

    assert "dynamic_horizon_forecast__issued_forecast_schedule" in expected
    assert expected["dynamic_horizon_forecast__issued_forecast_schedule"].job_name == (
        "dynamic_horizon_forecast__issued_forecast_job"
    )
    assert expected["dynamic_horizon_forecast__issued_forecast_schedule"].cron_schedule == (
        "15 * * * *"
    )
    assert "high_load_alert__issued_forecast_schedule" not in expected
    assert "load_pattern_anomaly__issued_forecast_schedule" not in expected
    assert "issued_forecast_schedule" not in expected


def test_stopped_issued_forecast_schedule_waits_until_turned_on_once_a_model_serves() -> None:
    """冷啟動期間發布排程刻意停用：回報 WAIT 並說明何時開啟，只在 --require-ready 時擋下。"""
    results = check_schedule_configuration(defs, running=ALL_SCHEDULES - {ISSUED_SCHEDULE})

    not_passing = [result for result in results if result.status is not CheckStatus.PASS]
    assert [(result.name, result.status) for result in not_passing] == [
        (f"schedule {ISSUED_SCHEDULE}", CheckStatus.WAIT)
    ]
    assert "not running" in not_passing[0].detail
    assert not_passing[0].detail.endswith("turn it on in the Dagster UI after a model serves")
    assert exit_code(results, require_ready=False) == 0
    assert exit_code(results, require_ready=True) == 1


def test_unregistered_or_drifted_issued_forecast_schedule_fails() -> None:
    issued_job = defs.resolve_job_def("dynamic_horizon_forecast__issued_forecast_job")
    drifted = Definitions(
        assets=all_assets,
        jobs=[issued_job],
        schedules=[
            ScheduleDefinition(
                name=ISSUED_SCHEDULE,
                job=issued_job,
                cron_schedule="0 * * * *",
                execution_timezone="Asia/Taipei",
            )
        ],
    )

    unregistered = check_schedule_configuration(
        _scoped_definitions(issuing=False), running=ALL_SCHEDULES
    )
    drift = check_schedule_configuration(drifted, running=ALL_SCHEDULES)

    missing = next(r for r in unregistered if r.name == f"schedule {ISSUED_SCHEDULE}")
    assert missing.status is CheckStatus.FAIL
    assert missing.detail == "not registered in Definitions"
    cron = next(r for r in drift if r.name == f"schedule {ISSUED_SCHEDULE}")
    assert cron.status is CheckStatus.FAIL
    assert "'15 * * * *'" in cron.detail and "'0 * * * *'" in cron.detail


def _issued_tick(results):
    return next(result for result in results if result.name == f"tick {ISSUED_SCHEDULE}")


def test_issued_forecast_tick_waits_until_a_model_serves_without_launching_a_run(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    results = run_smoke_check(Deployment(defs, test_repo, dagster_instance, NOW))

    tick = _issued_tick(results)
    assert tick.status is CheckStatus.WAIT
    assert "would skip" in tick.detail
    assert "No platform training result of dynamic_horizon_forecast" in tick.detail
    assert dagster_instance.get_runs() == []


def test_issued_forecast_tick_would_issue_once_a_model_serves_without_launching_a_run(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_host: ModelHost
) -> None:
    install_model_double(model_host)

    results = run_smoke_check(
        Deployment(defs, test_repo, dagster_instance, NOW), task_id=DYNAMIC_HORIZON_FORECAST
    )

    tick = _issued_tick(results)
    assert (tick.status, tick.detail) == (CheckStatus.PASS, "would request a run")
    assert dagster_instance.get_runs() == []


def _track_record_schedule(results):
    return next(r for r in results if r.name == f"schedule {TRACK_RECORD_SCHEDULE}")


def test_stopped_track_record_schedule_fails_because_it_needs_no_model() -> None:
    """不比照發布排程的 WAIT：彙整不依賴模型，冷啟動時就與擷取排程一起開啟。"""
    results = check_schedule_configuration(defs, running=ALL_SCHEDULES - {TRACK_RECORD_SCHEDULE})

    stopped = _track_record_schedule(results)
    assert stopped.status is CheckStatus.FAIL
    assert "not running" in stopped.detail
    assert exit_code(results, require_ready=False) == 1


def test_unregistered_or_drifted_track_record_schedule_fails() -> None:
    track_record_job = defs.resolve_job_def("dynamic_horizon_forecast__forecast_track_record_job")
    drifted = Definitions(
        assets=all_assets,
        jobs=[track_record_job],
        schedules=[
            ScheduleDefinition(
                name=TRACK_RECORD_SCHEDULE,
                job=track_record_job,
                cron_schedule="15 * * * *",
                execution_timezone="Asia/Taipei",
            )
        ],
    )

    missing = _track_record_schedule(
        check_schedule_configuration(_scoped_definitions(), running=ALL_SCHEDULES)
    )
    cron = _track_record_schedule(check_schedule_configuration(drifted, running=ALL_SCHEDULES))

    assert (missing.status, missing.detail) == (CheckStatus.FAIL, "not registered in Definitions")
    assert cron.status is CheckStatus.FAIL
    assert "'25 * * * *'" in cron.detail and "'15 * * * *'" in cron.detail


def test_track_record_schedule_check_survives_task_scope_without_launching_a_run(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int
) -> None:
    results = run_smoke_check(
        Deployment(defs, test_repo, dagster_instance, NOW), task_id=DYNAMIC_HORIZON_FORECAST
    )

    assert _track_record_schedule(results).status is CheckStatus.FAIL
    assert dagster_instance.get_runs() == []


def _export_schedule(results):
    return next(r for r in results if r.name == f"schedule {EXPORT_SCHEDULE}")


def test_stopped_export_schedule_fails_because_it_needs_no_model() -> None:
    """匯出不依賴模型，尚無已發布預報時照常輸出空狀態，因此比照預報實績排程。"""
    results = check_schedule_configuration(defs, running=ALL_SCHEDULES - {EXPORT_SCHEDULE})

    stopped = _export_schedule(results)
    assert stopped.status is CheckStatus.FAIL
    assert "not running" in stopped.detail


def test_unregistered_or_drifted_export_schedule_fails() -> None:
    export_job = defs.resolve_job_def("forecast_view_export_job")
    drifted = Definitions(
        assets=all_assets,
        jobs=[export_job],
        schedules=[
            ScheduleDefinition(
                name=EXPORT_SCHEDULE,
                job=export_job,
                cron_schedule="25 * * * *",
                execution_timezone="Asia/Taipei",
            )
        ],
    )

    missing = _export_schedule(
        check_schedule_configuration(_scoped_definitions(), running=ALL_SCHEDULES)
    )
    cron = _export_schedule(check_schedule_configuration(drifted, running=ALL_SCHEDULES))

    assert (missing.status, missing.detail) == (CheckStatus.FAIL, "not registered in Definitions")
    assert cron.status is CheckStatus.FAIL
    assert "'35 * * * *'" in cron.detail and "'25 * * * *'" in cron.detail


def _model_line(results, task_id: str = DYNAMIC_HORIZON_FORECAST):
    return next(result for result in results if result.name == f"{task_id} model")


def _ready_deployment(test_repo: TimeSeriesRepository, dagster_instance) -> Deployment:
    write_derived_load(
        test_repo.engine, derived_hourly_load(TEST_MIN_LOAD_HOURS, datetime(2026, 9, 26, 23, 0))
    )
    return Deployment(_scoped_definitions(), test_repo, dagster_instance, NOW)


def _forecast_readiness(deployment: Deployment) -> list[CheckResult]:
    """The readiness lines of the dynamic horizon forecast, with its policies as they stand now."""
    return check_downstream_readiness(
        deployment, {DYNAMIC_HORIZON_FORECAST: deployed_task(DYNAMIC_HORIZON_FORECAST)}
    )


def _serves(host: ModelHost) -> None:
    """No materialization exists, as after the dagster_home volume was removed."""
    install_model_double(host)


def _serves_a_model_whose_files_are_gone(host: ModelHost) -> None:
    shutil.rmtree(install_model_double(host).directory)


def _has_a_winner_no_activation_names(host: ModelHost) -> None:
    winner = unactivated_model_double(host).sha256
    record_verdict(host.engine, DYNAMIC_HORIZON_FORECAST, winner, at=NOW)


def _lost_the_gate(host: ModelHost) -> None:
    record_verdict(host.engine, DYNAMIC_HORIZON_FORECAST, "1" * 64, verdict=Verdict.FAILED, at=NOW)


def _has_no_record(host: ModelHost) -> None:
    pass


@pytest.mark.parametrize(
    ("arrange", "status", "stage"),
    [
        (_serves, CheckStatus.PASS, "SERVING"),
        (_serves_a_model_whose_files_are_gone, CheckStatus.FAIL, "SERVING_MODEL_NOT_STORED"),
        (_has_a_winner_no_activation_names, CheckStatus.WAIT, "AWAITING_ACTIVATION"),
        (_lost_the_gate, CheckStatus.WAIT, "AWAITING_GATE_WINNER"),
        (_has_no_record, CheckStatus.WAIT, "AWAITING_FIRST_TRAINING"),
    ],
)
def test_the_model_line_reports_the_stage_and_only_a_missing_serving_model_fails(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    model_host: ModelHost,
    arrange: Callable[[ModelHost], None],
    status: CheckStatus,
    stage: str,
) -> None:
    deployment = _ready_deployment(test_repo, dagster_instance)
    arrange(model_host)

    model = _model_line(_forecast_readiness(deployment))

    assert model.status is status
    assert model.detail.startswith(f"{stage}: ")
    assert exit_code([model], require_ready=False) == (status is CheckStatus.FAIL)
    assert exit_code([model], require_ready=True) == (status is not CheckStatus.PASS)


def test_the_model_line_waits_for_the_legacy_rows_to_be_removed(
    legacy_upgraded_engine, dagster_instance, min_hours: int, isolated_models_dir: Path
) -> None:
    repository = TimeSeriesRepository(engine=legacy_upgraded_engine, auto_init=False)

    model = _model_line(
        _forecast_readiness(Deployment(_scoped_definitions(), repository, dagster_instance, NOW))
    )

    assert model.status is CheckStatus.WAIT
    assert model.detail.startswith("BLOCKED_BY_LEGACY_ROWS: ")


def test_task_scope_reports_only_the_scoped_task_model_line(
    test_repo: TimeSeriesRepository, dagster_instance, min_hours: int, model_host: ModelHost
) -> None:
    other_tasks = set(deployed_tasks()) - {DYNAMIC_HORIZON_FORECAST}
    for task_id in other_tasks:
        install_model_double(model_host, task_id)

    results = run_smoke_check(
        Deployment(defs, test_repo, dagster_instance, NOW), task_id=DYNAMIC_HORIZON_FORECAST
    )

    assert [result.name for result in results if result.name.endswith(" model")] == [
        "dynamic_horizon_forecast model"
    ]
    assert other_tasks


def _drop_gate_verdicts(repository: TimeSeriesRepository) -> str:
    with repository.engine.begin() as connection:
        connection.execute(text("DROP TABLE gate_verdict"))
    return "no such table: gate_verdict"


def _break_the_model_store(_repository: TimeSeriesRepository) -> str:
    make_model_store_unreadable(settings.models_dir)
    return "Too many levels of symbolic links"


@pytest.mark.parametrize("break_it", [_drop_gate_verdicts, _break_the_model_store])
def test_unreadable_records_or_models_fail_the_model_line_only_and_say_why(
    test_repo: TimeSeriesRepository,
    dagster_instance,
    min_hours: int,
    break_it: Callable[[TimeSeriesRepository], str],
) -> None:
    deployment = _ready_deployment(test_repo, dagster_instance)
    why = break_it(test_repo)

    results = _forecast_readiness(deployment)

    model = _model_line(results)
    assert model.status is CheckStatus.FAIL
    assert "Cannot read the platform records or the model store" in model.detail
    assert why in model.detail
    others = [result for result in results if result is not model]
    assert len(others) == 4
    assert {result.status for result in others} == {CheckStatus.PASS}


def test_failing_tick_closes_the_instance_it_opened(
    test_repo: TimeSeriesRepository,
    min_hours: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tick that raises must not leave a closed instance current for later Definitions loads."""

    def unreadable(*_: object, **__: object) -> None:
        raise OSError("serving state unreadable")

    monkeypatch.setattr("shiro_mlops.ml_tasks.model_versions.load_serving_state", unreadable)
    scope = {DYNAMIC_HORIZON_FORECAST: deployed_task(DYNAMIC_HORIZON_FORECAST)}
    (tmp_path / "instance").mkdir()
    with DagsterInstance.local_temp(tempdir=str(tmp_path / "instance")) as instance:
        deployment = _ready_deployment(test_repo, instance)
        ticks = [
            result
            for result in check_downstream_readiness(deployment, scope)
            if result.name.startswith("tick ")
        ]
        assert CheckStatus.FAIL in {result.status for result in ticks}
    # 釋放對已關閉 instance 的參照，殘留的 weakref 才會像下一個測試那樣失效。
    del instance, deployment
    gc.collect()

    assert _scoped_definitions().resolve_asset_graph() is not None


def test_a_task_without_training_checks_only_load_freshness_and_its_monitoring(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    """A pinned-only task has no accumulation minimum, cold-start stage or training job (#483)."""
    task = replace(deployed_task(DYNAMIC_HORIZON_FORECAST), training=None)
    scope = {DYNAMIC_HORIZON_FORECAST: task}
    pipelines = build_task_pipelines(scope)
    pinned_only = Definitions(
        assets=all_assets,
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        schedules=[schedule for pipeline in pipelines for schedule in pipeline.schedules],
        resources=defs.resources,
    )
    write_derived_load(test_repo.engine, derived_hourly_load(10, datetime(2026, 9, 26, 23, 0)))
    names = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)

    readiness = check_downstream_readiness(
        Deployment(pinned_only, test_repo, dagster_instance, NOW), scope
    )
    boundaries = check_load_consumer_boundaries(pinned_only, scope)

    assert _statuses(readiness) == {
        f"{DYNAMIC_HORIZON_FORECAST} load freshness": CheckStatus.PASS,
        f"tick {names.monitoring_schedule}": CheckStatus.PASS,
    }
    assert _statuses(boundaries) == {f"job {names.monitoring_job}": CheckStatus.PASS}


def test_fresh_database_source_constraint_passes(
    test_repo: TimeSeriesRepository, dagster_instance
) -> None:
    result = check_load_source_constraint(Deployment(defs, test_repo, dagster_instance, NOW))

    assert result.name == LOAD_SOURCE_CHECK
    assert result.status is CheckStatus.PASS
    assert "NOT NULL" in result.detail


def test_upgraded_database_with_legacy_rows_waits_for_the_removal_guide(
    legacy_upgraded_engine, dagster_instance
) -> None:
    repository = TimeSeriesRepository(engine=legacy_upgraded_engine, auto_init=False)

    result = check_load_source_constraint(Deployment(defs, repository, dagster_instance, NOW))

    assert result.status is CheckStatus.WAIT
    assert "1 legacy row" in result.detail
    assert "remove-legacy-d015046-load-rows.md from section 3" in result.detail
    assert exit_code([result], require_ready=False) == 0
    assert exit_code([result], require_ready=True) == 1


def test_upgraded_database_without_legacy_rows_fails_until_not_null_is_added(
    legacy_upgraded_engine, dagster_instance
) -> None:
    with legacy_upgraded_engine.begin() as connection:
        connection.execute(text("DELETE FROM raw_taipower_load WHERE source IS NULL"))
    repository = TimeSeriesRepository(engine=legacy_upgraded_engine, auto_init=False)

    result = check_load_source_constraint(Deployment(defs, repository, dagster_instance, NOW))

    assert result.status is CheckStatus.FAIL
    assert "ALTER TABLE raw_taipower_load ALTER COLUMN source SET NOT NULL" in result.detail
    assert exit_code([result], require_ready=False) == 1


def test_unreachable_database_fails_the_source_constraint_without_raising(
    dagster_instance, tmp_path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'missing' / 'database.db'}")
    unreachable = TimeSeriesRepository(engine=engine, auto_init=False)

    try:
        result = check_load_source_constraint(Deployment(defs, unreachable, dagster_instance, NOW))
    finally:
        engine.dispose()

    assert result.status is CheckStatus.FAIL
    assert result.detail.startswith("Cannot read raw_taipower_load: ")
