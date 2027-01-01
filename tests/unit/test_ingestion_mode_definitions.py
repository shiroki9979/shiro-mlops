"""Which jobs, schedules and assets the Definitions of each ingestion mode register."""

import os
import subprocess
import sys

from dagster import Definitions

from shiro_mlops.core.config import IngestionMode
from shiro_mlops.ml_tasks.deployed import deployed_tasks
from shiro_mlops.pipelines.definitions import build_definitions, defs

DIRECT_INGESTION_JOBS = {
    "taipower_supply_demand_snapshot_job",
    "cwa_observation_ingestion_job",
    "cwa_forecast_ingestion_job",
}
DIRECT_INGESTION_SCHEDULES = {
    "taipower_supply_demand_snapshot_schedule",
    "cwa_observation_ingestion_job_schedule",
    "cwa_forecast_ingestion_job_schedule",
}
DIRECT_INGESTION_ASSETS = {
    "raw_taipower_supply_demand_snapshot",
    "raw_taipower_regional_supply_demand_snapshot",
    "raw_taipower_unit_generation_snapshot",
    "raw_cwa_station_observation",
    "raw_cwa_township_forecast",
}
# 已部署的任務都由平台訓練，所以各有兩個 job 與兩個排程。
TASK_JOBS = ("training", "monitoring")
OTHER_JOBS = {
    *(f"{task_id}__{kind}_job" for task_id in deployed_tasks() for kind in TASK_JOBS),
    "hourly_actual_load_job",
    "dynamic_horizon_forecast__issued_forecast_job",
    "dynamic_horizon_forecast__forecast_track_record_job",
    "forecast_view_export_job",
    "handoff_evaluation_job",
    "platform_model_cleanup_job",
    "on_prem_backup_job",
}
OTHER_SCHEDULES = {
    *(f"{task_id}__{kind}_schedule" for task_id in deployed_tasks() for kind in TASK_JOBS),
    "hourly_actual_load_schedule",
    "dynamic_horizon_forecast__issued_forecast_schedule",
    "dynamic_horizon_forecast__forecast_track_record_schedule",
    "forecast_view_export_schedule",
    "platform_model_cleanup_schedule",
    "on_prem_backup_schedule",
}


def _jobs(definitions: Definitions) -> set[str]:
    return {job.name for job in definitions.jobs or ()}


def _schedules(definitions: Definitions) -> set[str]:
    return {schedule.name for schedule in definitions.schedules or ()}


def _assets(definitions: Definitions) -> set[str]:
    return {spec.key.to_user_string() for spec in definitions.resolve_all_asset_specs()}


def test_direct_ingestion_registers_every_ingestion_job_and_schedule() -> None:
    definitions = build_definitions(IngestionMode.DIRECT)

    assert _jobs(definitions) == DIRECT_INGESTION_JOBS | OTHER_JOBS
    assert _schedules(definitions) == DIRECT_INGESTION_SCHEDULES | OTHER_SCHEDULES


def test_s3_import_registers_no_direct_ingestion_job_or_schedule() -> None:
    definitions = build_definitions(IngestionMode.S3_IMPORT)

    assert _jobs(definitions) == OTHER_JOBS
    assert _schedules(definitions) == OTHER_SCHEDULES


def test_both_modes_register_the_same_loadable_assets() -> None:
    direct = build_definitions(IngestionMode.DIRECT)
    s3_import = build_definitions(IngestionMode.S3_IMPORT)

    assert _assets(s3_import) == _assets(direct)
    assert _assets(s3_import) >= DIRECT_INGESTION_ASSETS
    Definitions.validate_loadable(s3_import)


def test_a_stack_without_a_bucket_deploys_the_direct_ingestion_definitions() -> None:
    assert _jobs(defs) == DIRECT_INGESTION_JOBS | OTHER_JOBS
    assert _schedules(defs) == DIRECT_INGESTION_SCHEDULES | OTHER_SCHEDULES


def test_a_stack_with_a_bucket_deploys_the_s3_import_definitions() -> None:
    """The code location reads the mode while it is imported, so this runs in its own process."""
    list_jobs = (
        "from shiro_mlops.pipelines.definitions import defs\n"
        "print(*(job.name for job in defs.jobs))"
    )

    listed = subprocess.run(
        [sys.executable, "-c", list_jobs],
        env={**os.environ, "RAW_RESPONSES_S3_BUCKET": "raw-responses-bucket"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert set(listed.stdout.splitlines()[-1].split()) == OTHER_JOBS
