"""Shared, source-centric Dagster assets: ingestion plus the frozen Feast export.

Per-task features, model, and monitoring assets come from the asset factory in
``src/shiro_mlops/pipelines/task_pipelines.py``.
"""

from datetime import datetime

import pandas as pd
from dagster import (
    AssetExecutionContext,
    AssetIn,
    AssetKey,
    AssetOut,
    Backoff,
    Failure,
    MetadataValue,
    RetryPolicy,
    asset,
    multi_asset,
)

from shiro_mlops.core.config import IngestionMode, settings
from shiro_mlops.data.cwa_client import (
    CWA_INGESTION_COMPLETE,
    CWAForecastRelease,
    CWAObservationBatch,
    CWASource,
)
from shiro_mlops.data.cwa_weather_store import CWAWeatherStore
from shiro_mlops.data.fetch_time import fetch_with_receipt_time
from shiro_mlops.data.hourly_actual_load import ONE_HOUR
from shiro_mlops.data.hourly_actual_load_store import (
    HourlyActualLoadStore,
    ScheduledDerivation,
    ScheduledDerivationPolicy,
)
from shiro_mlops.data.taipower_regional_supply_demand import (
    RegionalSupplyDemandSource,
    TaipowerRegionalSupplyDemandSnapshot,
    parse_regional_supply_demand_csv,
)
from shiro_mlops.data.taipower_supply_demand import (
    SupplyDemandSource,
    TaipowerSupplyDemandSnapshot,
    floor_to_ten_minutes,
    parse_supply_demand_payload,
)
from shiro_mlops.data.taipower_unit_generation import (
    TaipowerUnitGenerationSnapshot,
    UnitGenerationSource,
    parse_unit_generation_payload,
)
from shiro_mlops.features.feast_export import build_feast_feature_frames
from shiro_mlops.pipelines.execution_origin import WithoutTick, run_as_of
from shiro_mlops.pipelines.run_start_import import import_before_reading, import_metadata
from shiro_mlops.pipelines.task_names import TaskPipelineNames
from shiro_mlops.pipelines.task_pipelines import TIME_SERIES_REPO
from shiro_mlops.raw_import.derivation_backlog import DerivationBacklog
from shiro_mlops.raw_import.run_start import RunStartImport
from shiro_mlops.tasks.definition import HOURLY_ACTUAL_LOAD_TARGET
from shiro_mlops.tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.tasks.ingested_sources import SERIES_SOURCES
from shiro_mlops.tasks.runner import training_data_from_table

FEAST_TASK_NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
FEAST_EXPORT_ASSET = f"{DYNAMIC_HORIZON_FORECAST}_feast_export"

CWA_SOURCE = "cwa_source"
TAIPOWER_SUPPLY_DEMAND_SOURCE = "taipower_supply_demand_source"
TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE = "taipower_regional_supply_demand_source"
TAIPOWER_UNIT_GENERATION_SOURCE = "taipower_unit_generation_source"


# 區域快照是全台逐時實際負載的唯一來源且無法回補，故重試比其他即時快照更久；
# Dagster 指數退避等待 (2^n - 1) × delay，即 10、30、70 秒，約 110 秒內結束，
# 仍早於下一個 10 分鐘 slot。
TAIPOWER_REGIONAL_SNAPSHOT_RETRY_POLICY = RetryPolicy(
    max_retries=3,
    delay=10,
    backoff=Backoff.EXPONENTIAL,
)


def _refuse_unless_direct_ingestion() -> None:
    """Fail the run, without retries, unless this stack's ingestion mode is direct ingestion.

    Every asset that fetches from an external source calls this first. S3 import mode registers no
    schedule for them, but a manual materialization or a re-execution still reaches the asset.
    """
    if settings.ingestion_mode is not IngestionMode.DIRECT:
        raise Failure(
            description=(
                "This stack does not fetch from the external sources: RAW_RESPONSES_S3_BUCKET is "
                "set, so only the import writes ingested data. To go back to direct ingestion, "
                "unset RAW_RESPONSES_S3_BUCKET first."
            ),
            allow_retries=False,
        )


@asset(
    name="raw_cwa_station_observation",
    group_name="ingestion",
    description="Fetch and persist canonical CWA station observations",
    required_resource_keys={TIME_SERIES_REPO, CWA_SOURCE},
)
def raw_cwa_station_observation(context: AssetExecutionContext) -> CWAObservationBatch:
    """Asset: canonical CWA station observation batch."""
    _refuse_unless_direct_ingestion()
    source: CWASource = getattr(context.resources, CWA_SOURCE)
    batch = source.fetch_observation_batch(locations=settings.cwa_locations)
    store: CWAWeatherStore = getattr(context.resources, TIME_SERIES_REPO).cwa_weather_store
    write = store.upsert_cwa_observation_batch(batch)
    overwrites = {
        "row_count": write.rows,
        "overwritten_null_filled_rows": write.null_filled_rows,
        "overwritten_value_changed_rows": write.value_changed_rows,
    }
    context.log.info("Persisted CWA station observations: %s", overwrites)
    context.add_output_metadata(overwrites)
    if batch.status != CWA_INGESTION_COMPLETE:
        missing = ", ".join(batch.missing_station_ids)
        raise RuntimeError(f"CWA observation batch incomplete; missing station IDs: {missing}")
    return batch


@asset(
    name="raw_cwa_township_forecast",
    group_name="ingestion",
    description="Fetch and persist canonical CWA township forecast vintages",
    required_resource_keys={TIME_SERIES_REPO, CWA_SOURCE},
)
def raw_cwa_township_forecast(context: AssetExecutionContext) -> list[CWAForecastRelease]:
    """Asset: canonical CWA township forecast releases for three-day and weekly products."""
    _refuse_unless_direct_ingestion()
    source: CWASource = getattr(context.resources, CWA_SOURCE)
    store: CWAWeatherStore = getattr(context.resources, TIME_SERIES_REPO).cwa_weather_store
    releases: list[CWAForecastRelease] = []
    missing: dict[str, tuple[str, ...]] = {}
    for dataset_id in ("F-D0047-089", "F-D0047-091"):
        release = source.fetch_forecast_release(dataset_id, locations=settings.cwa_locations)
        releases.append(release)
        if release.status != CWA_INGESTION_COMPLETE:
            missing[dataset_id] = release.missing_geocodes
    write = store.upsert_cwa_forecast_releases(releases)
    overwrites = {"row_count": write.rows, "overwritten_rows": write.overwritten_rows}
    context.log.info("Persisted CWA township forecast rows: %s", overwrites)
    context.add_output_metadata(overwrites)
    if missing:
        details = "; ".join(
            f"{dataset}: {', '.join(values)}" for dataset, values in missing.items()
        )
        raise RuntimeError(f"CWA forecast release incomplete; missing Geocodes: {details}")
    return releases


def _observation_slot(context: AssetExecutionContext) -> datetime:
    """The ten-minute slot of the run's as_of, shared by all three realtime snapshots.

    Without a tick the slot falls back to the run's creation time, so a manual run or a
    re-execution writes what the realtime API serves now into the slot it is served in.
    """
    return floor_to_ten_minutes(run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW))


@asset(
    group_name="ingestion",
    description="Fetch current Taipower power supply-demand snapshot",
    required_resource_keys={TIME_SERIES_REPO, TAIPOWER_SUPPLY_DEMAND_SOURCE},
)
def raw_taipower_supply_demand_snapshot(
    context: AssetExecutionContext,
) -> TaipowerSupplyDemandSnapshot:
    """Asset: Taipower supply-demand snapshot upserted by observation slot."""
    _refuse_unless_direct_ingestion()
    observed_at = _observation_slot(context)
    source: SupplyDemandSource = getattr(context.resources, TAIPOWER_SUPPLY_DEMAND_SOURCE)
    payload, fetched_at = fetch_with_receipt_time(source)
    snapshot = parse_supply_demand_payload(payload, observed_at=observed_at)
    context.log.info(
        "Fetched supply-demand snapshot for observed_at=%s curr_load=%s",
        snapshot.observed_at.isoformat(),
        snapshot.curr_load_wan_kw,
    )
    getattr(context.resources, TIME_SERIES_REPO).supply_demand_store.upsert(
        snapshot, fetched_at=fetched_at
    )
    return snapshot


@asset(
    group_name="ingestion",
    description="Fetch current Taipower regional supply-demand snapshots",
    required_resource_keys={TIME_SERIES_REPO, TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE},
    retry_policy=TAIPOWER_REGIONAL_SNAPSHOT_RETRY_POLICY,
)
def raw_taipower_regional_supply_demand_snapshot(
    context: AssetExecutionContext,
) -> list[TaipowerRegionalSupplyDemandSnapshot]:
    """Asset: regional supply-demand snapshots upserted by observation slot and region."""
    _refuse_unless_direct_ingestion()
    observed_at = _observation_slot(context)
    source: RegionalSupplyDemandSource = getattr(
        context.resources, TAIPOWER_REGIONAL_SUPPLY_DEMAND_SOURCE
    )
    csv_text, fetched_at = fetch_with_receipt_time(source)
    snapshots = parse_regional_supply_demand_csv(csv_text, observed_at=observed_at)
    context.log.info(
        "Fetched %s regional supply-demand snapshots for observed_at=%s",
        len(snapshots),
        snapshots[0].observed_at.isoformat(),
    )
    getattr(context.resources, TIME_SERIES_REPO).regional_supply_demand_store.upsert(
        snapshots, fetched_at=fetched_at
    )
    return snapshots


@asset(
    group_name="ingestion",
    description="Derive nationwide hourly actual load from regional supply-demand snapshots",
    required_resource_keys={TIME_SERIES_REPO},
    deps=[raw_taipower_regional_supply_demand_snapshot],
)
def raw_taipower_load(context: AssetExecutionContext) -> pd.DataFrame:
    """Asset: recompute recent hours and any after the latest derived hour, then upsert them.

    Where this stack imports raw responses, it imports first and also recomputes the hours of
    every regional object imported since the last derivation, whichever run imported it.

    The run's as_of is the evaluation time: the tick for a run a schedule tick
    launched, otherwise the run's creation time, so a retry in the same run
    derives the same window.
    """
    repository = getattr(context.resources, TIME_SERIES_REPO)
    evaluated_at = run_as_of(context, without_tick=WithoutTick.FALL_BACK_TO_NOW)
    imported = import_before_reading(
        context,
        repository,
        reads=SERIES_SOURCES[HOURLY_ACTUAL_LOAD_TARGET],
        full_comparison_as_of=evaluated_at,
    )
    store: HourlyActualLoadStore = repository.hourly_actual_load_store
    policy = ScheduledDerivationPolicy(
        recompute_hours=settings.HOURLY_LOAD_RECOMPUTE_HOURS,
        max_catchup_hours=settings.HOURLY_LOAD_CATCHUP_MAX_HOURS,
        min_samples=settings.HOURLY_LOAD_MIN_SAMPLES,
    )
    if imported is None:
        derivation = store.derive_scheduled(evaluated_at, policy)
    else:
        backlog = DerivationBacklog(repository.engine)
        pending = backlog.pending(evaluated_at)
        derivation = store.derive_scheduled(evaluated_at, policy, imported_hours=pending.hours)
        backlog.settle(pending)
        _report_import(context, imported, derivation)
    gap = derivation.uncovered_gap
    if gap is not None:
        context.log.warning(
            "Hours in [%s, %s) exceed HOURLY_LOAD_CATCHUP_MAX_HOURS=%s and are not derived; "
            "run scripts/rederive_hourly_actual_load.py for that range",
            gap.start.isoformat(),
            gap.end.isoformat(),
            settings.HOURLY_LOAD_CATCHUP_MAX_HOURS,
        )
    window = derivation.window
    context.log.info(
        "Derived %s of %s hours in [%s, %s) from %s regional snapshots",
        derivation.written_hours,
        sum((w.end - w.start) // ONE_HOUR for w in (window, *derivation.imported_windows)),
        window.start.isoformat(),
        window.end.isoformat(),
        derivation.snapshot_count,
    )
    return derivation.hourly_load


def _report_import(
    context: AssetExecutionContext, imported: RunStartImport, derivation: ScheduledDerivation
) -> None:
    """Log and record what was imported, and the older hours derived again because of it."""
    windows = [
        {"start": window.start.isoformat(), "end": window.end.isoformat()}
        for window in derivation.imported_windows
    ]
    if windows:
        context.log.info("Imported snapshots called for earlier hours too: %s", windows)
    context.add_output_metadata(
        {**import_metadata(imported), "imported_windows": MetadataValue.json(windows)}
    )


@asset(
    group_name="ingestion",
    description="Fetch current Taipower unit net-generation snapshots",
    required_resource_keys={TIME_SERIES_REPO, TAIPOWER_UNIT_GENERATION_SOURCE},
)
def raw_taipower_unit_generation_snapshot(
    context: AssetExecutionContext,
) -> list[TaipowerUnitGenerationSnapshot]:
    """Asset: unit net-generation batch upserted by observation slot and unit identity.

    The output holds the snapshots only; the source response stays in the batch header.
    """
    _refuse_unless_direct_ingestion()
    observed_at = _observation_slot(context)
    source: UnitGenerationSource = getattr(context.resources, TAIPOWER_UNIT_GENERATION_SOURCE)
    payload, fetched_at = fetch_with_receipt_time(source)
    batch = parse_unit_generation_payload(payload, observed_at=observed_at)
    context.log.info(
        "Fetched %s unit-generation snapshots for observed_at=%s",
        len(batch.snapshots),
        batch.observed_at.isoformat(),
    )
    getattr(context.resources, TIME_SERIES_REPO).unit_generation_store.upsert(
        batch, fetched_at=fetched_at
    )
    return list(batch.snapshots)


@multi_asset(
    name=FEAST_EXPORT_ASSET,
    description="Publish the Feast offline Parquet contracts from the forecast training table",
    ins={"features": AssetIn(key=AssetKey(FEAST_TASK_NAMES.features))},
    outs={
        "taipower_features": AssetOut(
            group_name="features",
            io_manager_key="feast_io_manager",
            description="Feast Taipower offline Parquet contract",
        ),
        "weather_features": AssetOut(
            group_name="features",
            io_manager_key="feast_io_manager",
            description="Feast CWA weather offline Parquet contract",
        ),
    },
)
def feast_feature_export(
    context: AssetExecutionContext, features: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Publish the frozen Feast contracts from the dynamic horizon forecast's training table.

    Feast stays exclusive to this task (ADR-0009), so the export hangs off its
    features asset only and runs inside that task's training job.
    """
    data = training_data_from_table(deployed_task(DYNAMIC_HORIZON_FORECAST), features)
    frames = build_feast_feature_frames(data.load, data.weather)
    context.log.info(
        "Built Feast frames: %s load rows, %s weather rows",
        len(frames.taipower),
        len(frames.weather),
    )
    return frames.taipower, frames.weather
