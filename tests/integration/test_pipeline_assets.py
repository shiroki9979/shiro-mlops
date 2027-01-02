"""Integration tests for Dagster ingestion assets and database persistence."""

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from dagster import (
    AssetKey,
    DagsterInstance,
    Definitions,
    Failure,
    MetadataValue,
    ScheduleDefinition,
    build_asset_context,
    load_assets_from_modules,
    materialize,
)
from sqlalchemy.engine import Engine

from shiro_mlops.contracts.declaration import DECLARATION_FILE, Declaration
from shiro_mlops.core.config import settings
from shiro_mlops.core.io_managers import get_feast_parquet_io_manager, get_parquet_io_manager
from shiro_mlops.data.activation_store import ActivationStore
from shiro_mlops.data.cwa_client import CWAObservationBatch, CWAStationObservation
from shiro_mlops.data.cwa_weather_store import (
    CWAWeatherStore,
    ForecastReleaseWrite,
    ObservationBatchWrite,
)
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.servability_report_store import ServabilityReportStore
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.ml_tasks.candidate_evaluation import open_candidate_evaluator
from shiro_mlops.ml_tasks.definition import (
    load_task_definitions,
    replace_training,
    require_training,
)
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.ml_tasks.model_store import model_directory, model_directory_sha256
from shiro_mlops.ml_tasks.monitoring import read_published_report
from shiro_mlops.ml_tasks.servability import check_servability
from shiro_mlops.ml_tasks.serving_state import ServingStateError
from shiro_mlops.pipelines import assets as assets_module
from shiro_mlops.pipelines import task_pipelines
from shiro_mlops.pipelines.assets import (
    CWA_SOURCE,
    feast_feature_export,
    raw_cwa_station_observation,
    raw_cwa_township_forecast,
)
from shiro_mlops.pipelines.serving_reconciler import reconcile_tasks
from shiro_mlops.pipelines.smoke_check import (
    CheckStatus,
    Deployment,
    check_downstream_readiness,
    exit_code,
)
from shiro_mlops.pipelines.task_pipelines import (
    TaskPipelineNames,
    build_task_pipeline,
    build_task_pipelines,
    platform_model_versions,
)
from shiro_mlops.pipelines.tracking import TrackedRun
from tests.helpers import (
    REEXECUTION,
    FixtureCWASource,
    ScoringStandIn,
    canonical_observation_batch,
    derived_hourly_load,
    derived_load_series,
    forecast_release,
    hourly_load_with_weather,
    insert_other_source_load_row,
    override_task_policies,
    record_verdict,
    scheduled_run_tags,
    store_golden_artifact,
    township_forecast,
    unfetched_source_resources,
    write_derived_load,
    write_desired_state,
)
from tests.scenarios.cwa_overwrite_counts import OVERWRITE_SCENARIOS
from tests.scenarios.fetch_time import stored_rows

LAST_LOAD_HOUR = datetime(2026, 9, 26, 13, 0)
# 動態視界預報的 lag 168 先吃掉 7 天，再保留 14 天驗證窗，剩下的才是擬合列。
TRAINABLE_HOURS = 24 * 24
TAIPEI = ZoneInfo("Asia/Taipei")
TRACKED = TrackedRun(run_id="run-1", model_version="1")
NAMES = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
HOST_COMMIT = "4" * 40


def _features(repository: TimeSeriesRepository) -> pd.DataFrame:
    """Materialize the task's features asset in a manual run; a failure raises its ``Failure``."""
    features_asset = build_task_pipeline(deployed_tasks(), DYNAMIC_HORIZON_FORECAST).assets[0]
    result = materialize([features_asset], resources={"time_series_repo": repository})
    return result.output_for_node(NAMES.features)


def test_canonical_cwa_observation_asset_persists_batch_and_returns_complete():
    batch = CWAObservationBatch(
        fetched_at=LAST_LOAD_HOUR, missing_station_ids=(), raw_payload={}, observations=()
    )
    store = MagicMock(spec=CWAWeatherStore)
    store.upsert_cwa_observation_batch.return_value = ObservationBatchWrite(0, 0, 0)
    resources = {
        "time_series_repo": SimpleNamespace(cwa_weather_store=store),
        CWA_SOURCE: FixtureCWASource(batch),
    }
    with build_asset_context(resources=resources) as context:
        result = raw_cwa_station_observation(context)

    assert result is batch
    store.upsert_cwa_observation_batch.assert_called_once_with(batch)


def test_canonical_cwa_forecast_asset_persists_both_products():
    releases = [
        forecast_release(LAST_LOAD_HOUR, ()),
        replace(forecast_release(LAST_LOAD_HOUR, ()), dataset_id="F-D0047-091"),
    ]
    source = FixtureCWASource(
        forecast_releases={"F-D0047-089": releases[0], "F-D0047-091": releases[1]}
    )
    store = MagicMock(spec=CWAWeatherStore)
    store.upsert_cwa_forecast_releases.return_value = ForecastReleaseWrite(0, 0)
    resources = {"time_series_repo": SimpleNamespace(cwa_weather_store=store), CWA_SOURCE: source}
    with build_asset_context(resources=resources) as context:
        result = raw_cwa_township_forecast(context)

    assert result == releases
    store.upsert_cwa_forecast_releases.assert_called_once_with(releases)


@pytest.mark.parametrize("scenario", OVERWRITE_SCENARIOS)
def test_cwa_ingestion_records_overwritten_prediction_inputs_on_sqlite(
    scenario: str, sqlite_engine: Engine
) -> None:
    """ADR-0018 §5 2026-11-30：擷取的 metadata 記下這一批覆寫了幾列預測輸入。"""
    run, expected = OVERWRITE_SCENARIOS[scenario]

    metadata = run(sqlite_engine)

    assert {key: metadata[key] for key in expected} == expected


def test_incomplete_cwa_observation_batch_is_persisted_before_the_run_fails(
    test_repo: TimeSeriesRepository,
) -> None:
    """data-contracts.md §3.2：缺站的批次仍寫入所有有效觀測列，再讓 run 失敗並列出缺漏測站。"""
    batch = CWAObservationBatch(
        fetched_at=LAST_LOAD_HOUR,
        missing_station_ids=("467441", "467490"),
        raw_payload={},
        observations=(_station_observation("466920", 30.0),),
    )
    resources = {"time_series_repo": test_repo, CWA_SOURCE: FixtureCWASource(batch)}

    with (
        build_asset_context(resources=resources) as context,
        pytest.raises(RuntimeError, match="missing station IDs: 467441, 467490"),
    ):
        raw_cwa_station_observation(context)

    stored = test_repo.cwa_weather_store.fetch_cwa_station_observations(
        station_id="466920", known_by=None
    )
    assert list(stored["temperature_c"]) == [30.0]


def test_incomplete_cwa_forecast_release_is_persisted_before_the_run_fails(
    test_repo: TimeSeriesRepository,
) -> None:
    """data-contracts.md §3.2：缺行政區時兩個產品仍一起寫入，再讓 run 失敗並列出缺漏 Geocode。"""
    rows = (township_forecast(LAST_LOAD_HOUR, 30.0),)
    three_day = replace(forecast_release(LAST_LOAD_HOUR, rows), missing_geocodes=("64000000",))
    weekly = replace(forecast_release(LAST_LOAD_HOUR, rows), dataset_id="F-D0047-091")
    source = FixtureCWASource(forecast_releases={"F-D0047-089": three_day, "F-D0047-091": weekly})
    resources = {"time_series_repo": test_repo, CWA_SOURCE: source}

    with (
        build_asset_context(resources=resources) as context,
        pytest.raises(RuntimeError, match="missing Geocodes: F-D0047-089: 64000000$"),
    ):
        raw_cwa_township_forecast(context)

    stored = test_repo.cwa_weather_store.fetch_cwa_forecast_rows(geocode="63000050", known_by=None)
    assert sorted(stored["dataset_id"]) == ["F-D0047-089", "F-D0047-091"]


def test_direct_cwa_ingestion_keeps_the_whole_responses(test_repo: TimeSeriesRepository) -> None:
    """Only rows the import writes leave ``raw_payload`` empty (ADR-0021 §2.4)."""
    batch = CWAObservationBatch(
        fetched_at=LAST_LOAD_HOUR,
        missing_station_ids=(),
        raw_payload={"response": "observations"},
        observations=(_station_observation("466920", 30.0),),
    )
    releases = {
        dataset_id: replace(
            forecast_release(LAST_LOAD_HOUR, (township_forecast(LAST_LOAD_HOUR, 30.0),)),
            dataset_id=dataset_id,
            raw_payload={"response": dataset_id},
        )
        for dataset_id in ("F-D0047-089", "F-D0047-091")
    }
    source = FixtureCWASource(batch, forecast_releases=releases)

    with build_asset_context(
        resources={"time_series_repo": test_repo, CWA_SOURCE: source}
    ) as context:
        raw_cwa_station_observation(context)
        raw_cwa_township_forecast(context)

    [observed] = stored_rows(test_repo.engine, "raw_cwa_observation_batch")
    assert json.loads(observed["raw_payload"]) == batch.raw_payload
    forecast = stored_rows(test_repo.engine, "raw_cwa_forecast_release")
    assert {row["dataset_id"]: json.loads(row["raw_payload"]) for row in forecast} == {
        dataset_id: release.raw_payload for dataset_id, release in releases.items()
    }


def test_task_features_fail_without_derived_load(test_repo: TimeSeriesRepository) -> None:
    """Task features fail clearly without derived load instead of fetching an external source."""
    with pytest.raises(Failure, match="0 valid hourly observations"):
        _features(test_repo)


def test_task_features_read_weather_from_configured_reference_station(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The weather reference station comes from the CWA catalog the tasks load with, not a fixed code."""
    monkeypatch.setattr(
        settings,
        "CWA_LOCATION_ALLOWLIST",
        '{"Taipei": {"station_id": "999999", "geocode": "99999999"}}',
    )
    configured = load_task_definitions(settings.tasks_dir, settings.cwa_locations)
    monkeypatch.setitem(
        deployed_tasks(), DYNAMIC_HORIZON_FORECAST, configured[DYNAMIC_HORIZON_FORECAST]
    )
    override_task_policies(monkeypatch, min_training_hours=2)
    write_derived_load(test_repo.engine, derived_hourly_load(2, LAST_LOAD_HOUR))
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        CWAObservationBatch(
            fetched_at=LAST_LOAD_HOUR,
            missing_station_ids=(),
            raw_payload={},
            observations=tuple(
                _station_observation(station_id, temperature)
                for station_id, temperature in (("999999", 30.0), ("466920", 10.0))
            ),
        )
    )

    table = _features(test_repo)

    assert (
        table.loc[table["datetime"] == pd.Timestamp(LAST_LOAD_HOUR), "temperature"].item() == 30.0
    )


def _station_observation(station_id: str, temperature: float) -> CWAStationObservation:
    return CWAStationObservation(
        observed_at=LAST_LOAD_HOUR,
        station_id=station_id,
        station_name=station_id,
        town_code=None,
        temperature_c=temperature,
        relative_humidity_pct=70.0,
        air_pressure_hpa=None,
        precipitation_mm=None,
        wind_speed_m_s=None,
        wind_direction_deg=None,
    )


def test_task_features_refuse_training_below_minimum_accumulation(
    test_repo: TimeSeriesRepository,
) -> None:
    """With min_training_hours=672, even one missing hour blocks training and reports the gap."""
    write_derived_load(test_repo.engine, derived_hourly_load(671, LAST_LOAD_HOUR))
    with pytest.raises(Failure, match="671 valid hourly observations; 672 required") as error:
        _features(test_repo)

    assert error.value.metadata["valid_hours"].value == 671
    assert error.value.metadata["required_hours"].value == 672


def test_task_features_return_target_rows_once_minimum_accumulation_is_met(
    test_repo: TimeSeriesRepository,
) -> None:
    write_derived_load(test_repo.engine, derived_hourly_load(672, LAST_LOAD_HOUR))

    table = _features(test_repo)

    assert len(table) == 672
    assert table["datetime"].max() == pd.Timestamp(LAST_LOAD_HOUR)


def test_training_load_source_excludes_other_provenance(
    test_repo: TimeSeriesRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_task_policies(monkeypatch, min_training_hours=2)
    write_derived_load(test_repo.engine, derived_hourly_load(2, LAST_LOAD_HOUR))
    insert_other_source_load_row(test_repo.engine, datetime(2026, 9, 26, 11, 0), 99999.0)

    table = _features(test_repo)

    assert len(table) == 2
    assert 99999.0 not in table["load_mw"].tolist()


def test_dagster_materialize_ingestion_and_feature_pipeline(
    test_repo: TimeSeriesRepository,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    dagster_instance,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify Dagster materialize reads persisted load and weather through feature engineering."""
    # fixture 只有 48 小時；降低門檻以驗證特徵鏈路，門檻本身由上方測試涵蓋。
    override_task_policies(monkeypatch, min_training_hours=len(taipower_raw_df))
    observation_batch = CWAObservationBatch(
        fetched_at=cwa_obs_df["datetime"].max().to_pydatetime(),
        observations=tuple(
            CWAStationObservation(
                observed_at=row.datetime.to_pydatetime(),
                station_id="466920",
                station_name="Taipei",
                town_code="63000050",
                temperature_c=float(row.temperature),
                relative_humidity_pct=float(row.relative_humidity),
                air_pressure_hpa=None,
                precipitation_mm=None,
                wind_speed_m_s=None,
                wind_direction_deg=None,
            )
            for row in cwa_obs_df.itertuples()
        ),
        missing_station_ids=(),
        raw_payload={},
    )
    write_derived_load(test_repo.engine, taipower_raw_df)
    resources = {"time_series_repo": test_repo, CWA_SOURCE: FixtureCWASource(observation_batch)}
    with build_asset_context(resources=resources) as context:
        raw_cwa_station_observation(context)
    features_asset = build_task_pipeline(deployed_tasks(), DYNAMIC_HORIZON_FORECAST).assets[0]
    res = materialize(
        assets=[features_asset, feast_feature_export],
        resources={
            "time_series_repo": test_repo,
            "feast_io_manager": get_feast_parquet_io_manager(data_dir=settings.DATA_DIR),
        },
        instance=dagster_instance,
    )

    assert res.success
    training_table = res.output_for_node(NAMES.features)
    assert list(training_table.columns) == [
        "datetime",
        "subject",
        "load_mw",
        "temperature",
        "relative_humidity",
    ]

    persisted_load = derived_load_series(test_repo.engine)
    assert len(persisted_load) == len(taipower_raw_df)

    persisted_weather = test_repo.cwa_weather_store.fetch_weather_range(
        reference_point=settings.cwa_locations["Taipei"], known_by=None
    )
    assert len(persisted_weather) == len(cwa_obs_df)


@pytest.fixture
def trainable_load() -> pd.DataFrame:
    """24 days of rising nationwide load: enough to fit, validate on 14 days, and beat the naive baseline."""
    load, _ = hourly_load_with_weather(TRAINABLE_HOURS, LAST_LOAD_HOUR)
    return load.assign(load_mw=load["load_mw"] + 20.0 * np.arange(TRAINABLE_HOURS))[
        ["datetime", "load_mw"]
    ]


@pytest.fixture
def trainable_weather() -> CWAObservationBatch:
    """Taipei observations over every hour of ``trainable_load``."""
    _, weather = hourly_load_with_weather(TRAINABLE_HOURS, LAST_LOAD_HOUR)
    return canonical_observation_batch(weather.assign(location="Taipei"))


def _trainable_task_definitions(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> Definitions:
    """Task jobs over a repository holding exactly enough history to train."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    override_task_policies(monkeypatch, min_training_hours=len(trainable_load))
    write_derived_load(test_repo.engine, trainable_load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(trainable_weather)
    return _task_job_definitions(test_repo, tmp_path)


def _task_job_definitions(test_repo: TimeSeriesRepository, tmp_path) -> Definitions:
    """Task jobs built from the deployed task definitions as they stand now."""
    pipelines = build_task_pipelines(deployed_tasks())
    return Definitions(
        assets=[
            *load_assets_from_modules([assets_module]),
            *(asset for pipeline in pipelines for asset in pipeline.assets),
        ],
        jobs=[job for pipeline in pipelines for job in pipeline.jobs],
        resources={
            "time_series_repo": test_repo,
            "io_manager": get_parquet_io_manager(data_dir=tmp_path),
            "feast_io_manager": get_feast_parquet_io_manager(data_dir=tmp_path),
            **unfetched_source_resources(),
        },
    )


def _latest_model_metadata(instance) -> dict:
    event = instance.get_latest_materialization_event(AssetKey(NAMES.model))
    return event.asset_materialization.metadata


def _gated_candidate(engine: Engine) -> GateVerdict:
    (recorded,) = GateVerdictStore(engine).history(DYNAMIC_HORIZON_FORECAST)
    return recorded.verdict


def test_model_materialization_records_the_trained_model_hash_verdict_and_mlflow_version(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manual run reads as of now, long after the data: no origin to score, so inconclusive.

    The task then awaits a gate winner, which is a wait and not a failure (#569).
    """
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )

    with patch(
        "shiro_mlops.pipelines.task_pipelines.log_training_run",
        return_value=TrackedRun(run_id="run-1", model_version="7"),
    ) as log_training_run:
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance
        )

    assert training.success
    metadata = _latest_model_metadata(dagster_instance)
    verdict = _gated_candidate(test_repo.engine)
    assert metadata["model_sha256"] == MetadataValue.text(verdict.candidate_sha256)
    assert metadata["mlflow_model_version"] == MetadataValue.text("7")
    assert metadata["gate_verdict"] == MetadataValue.text("inconclusive")
    assert log_training_run.call_args.kwargs["tags"]["gate_verdict"] == "inconclusive"
    assert training.output_for_node(NAMES.model)["model_path"] is None
    assert ActivationStore(test_repo.engine).latest(DYNAMIC_HORIZON_FORECAST) is None

    (model_line,) = (
        result
        for result in check_downstream_readiness(
            Deployment(job_defs, test_repo, dagster_instance, now=LAST_LOAD_HOUR),
            {DYNAMIC_HORIZON_FORECAST: deployed_task(DYNAMIC_HORIZON_FORECAST)},
        )
        if result.name == f"{DYNAMIC_HORIZON_FORECAST} model"
    )
    assert model_line.status is CheckStatus.WAIT
    assert model_line.detail.startswith("AWAITING_GATE_WINNER: ")
    assert f"inconclusive at {verdict.evaluated_at.isoformat()}" in model_line.detail
    assert verdict.report["reason"] in model_line.detail
    assert exit_code([model_line], require_ready=False) == 0
    assert exit_code([model_line], require_ready=True) == 1


def _train_with_n_estimators(
    test_repo: TimeSeriesRepository,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    n_estimators: int,
    *,
    tags: dict[str, str],
):
    """Run the training job with a model size of ``n_estimators``; return its model materialization."""
    tasks = deployed_tasks()
    task = tasks[DYNAMIC_HORIZON_FORECAST]
    params = require_training(task).params
    monkeypatch.setitem(
        tasks,
        DYNAMIC_HORIZON_FORECAST,
        replace_training(
            task,
            params=params.model_copy(
                update={"model": params.model.model_copy(update={"n_estimators": n_estimators})}
            ),
        ),
    )
    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        result = (
            _task_job_definitions(test_repo, tmp_path)
            .resolve_job_def(NAMES.training_job)
            .execute_in_process(instance=DagsterInstance.ephemeral(), tags=tags)
        )
    assert result.success
    (materialization,) = result.asset_materializations_for_node(NAMES.model)
    return materialization.metadata


def test_only_training_results_that_win_the_gate_become_the_platform_model(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scheduled at the data's end, the gate scores the 14 validation days.

    The first result beats the naive baseline (cold start) and becomes the platform
    model; a one-tree model then loses to it: it is not stored, and the run still
    succeeds. Training writes no activation: the reconciler makes the platform model
    serve. The winner declares the commit of the newest worktree update record.
    """
    _trainable_task_definitions(test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch)
    WorktreeUpdateStore(test_repo.engine).append(
        WorktreeUpdate(
            from_commit="0" * 40,
            to_commit=HOST_COMMIT,
            target_commit=HOST_COMMIT,
            method=UpdateMethod.FULL,
            outcome=UpdateOutcome.SUCCEEDED,
            forced=False,
            detail="",
            updated_at=datetime(2026, 9, 26, 12, 0),
        )
    )
    tick = (trainable_load["datetime"].max() + pd.Timedelta(hours=1)).to_pydatetime()
    tags = scheduled_run_tags(
        _task_schedule(NAMES.training_schedule),
        tick.replace(tzinfo=TAIPEI),
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )

    winner = _train_with_n_estimators(test_repo, tmp_path, monkeypatch, 100, tags=tags)
    loser = _train_with_n_estimators(test_repo, tmp_path, monkeypatch, 1, tags=tags)

    assert (winner["gate_verdict"].value, loser["gate_verdict"].value) == ("passed", "failed")
    assert winner["gate_opponent_sha256"] == MetadataValue.null()
    assert loser["gate_opponent_sha256"].value == winner["model_sha256"].value
    assert ActivationStore(test_repo.engine).history(DYNAMIC_HORIZON_FORECAST) == ()
    assert (
        platform_model_versions(test_repo.engine).snapshot(DYNAMIC_HORIZON_FORECAST).platform_sha256
        == winner["model_sha256"].value
    )
    stored = model_directory(
        settings.models_dir, DYNAMIC_HORIZON_FORECAST, winner["model_sha256"].value
    )
    assert model_directory_sha256(stored) == winner["model_sha256"].value
    declared = Declaration.from_json((stored / DECLARATION_FILE).read_text(encoding="utf-8"))
    assert declared.provenance.origin == "platform"
    assert declared.provenance.commit == HOST_COMMIT
    assert not model_directory(
        settings.models_dir, DYNAMIC_HORIZON_FORECAST, loser["model_sha256"].value
    ).exists()
    (report,) = ServabilityReportStore(test_repo.engine).for_model(
        DYNAMIC_HORIZON_FORECAST, loser["model_sha256"].value
    )
    assert report.check.servable


def test_a_manual_training_run_trains_while_auto_train_is_off(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``auto_train`` only stops the schedule (ADR-0020 §2.2)."""
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    serving = tmp_path / "repo" / "serving"
    serving.mkdir(parents=True)
    for task_id in deployed_tasks():
        (serving / f"{task_id}.toml").write_text("auto_train = false\n", encoding="utf-8")
    monkeypatch.setattr(settings, "REPO_ROOT", serving.parent)

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance
        )

    assert training.success
    assert _gated_candidate(test_repo.engine).candidate_sha256 == (
        _latest_model_metadata(dagster_instance)["model_sha256"].value
    )


def test_a_training_result_that_is_not_servable_fails_the_run_before_the_gate(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    # 成品超過大小上限即不可服務；以 1 位元組的上限模擬。改預設值而不換掉名稱，由哪個 module 檢查都有效。
    monkeypatch.setitem(check_servability.__kwdefaults__, "max_total_bytes", 1)

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance, raise_on_error=False
        )

    assert not training.success
    failure = training.failure_data_for_node(NAMES.model)
    assert failure is not None and failure.user_failure_data is not None
    sha256 = failure.user_failure_data.metadata["model_sha256"].value
    (report,) = ServabilityReportStore(test_repo.engine).for_model(DYNAMIC_HORIZON_FORECAST, sha256)
    assert not report.check.servable
    assert [v["rule"] for v in report.check.violations] == ["servability-size-exceeded"]
    assert failure.user_failure_data.metadata["servability_rules"] == MetadataValue.text(
        "servability-size-exceeded"
    )
    assert failure.user_failure_data.description == (
        f"{DYNAMIC_HORIZON_FORECAST} training result is not servable:\n"
        f"not servable (last stage run: {report.check.stage})\n"
        f"- servability-size-exceeded at <artifact>: {report.check.violations[0]['message']}"
    )
    assert GateVerdictStore(test_repo.engine).history(DYNAMIC_HORIZON_FORECAST) == ()
    assert ActivationStore(test_repo.engine).latest(DYNAMIC_HORIZON_FORECAST) is None


def _train_a_winner_over_a_platform_model(
    job_defs: Definitions,
    engine: Engine,
    instance: DagsterInstance,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, dict[int, list[str]]]:
    """Train once with the gate's scoring stood in; the replaced model and the run's log by level.

    The stored platform model never served, so only the desired state decides whether it
    is removed. Monitoring is left out: it fails by itself on an invalid desired state.
    """
    replaced = store_golden_artifact(settings.models_dir, DYNAMIC_HORIZON_FORECAST)
    record_verdict(engine, DYNAMIC_HORIZON_FORECAST, replaced, at=datetime(2026, 9, 1))
    scoring = ScoringStandIn(Verdict.PASSED)
    monkeypatch.setattr(
        task_pipelines,
        "open_candidate_evaluator",
        partial(open_candidate_evaluator, evaluate=scoring),
    )

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=instance, asset_selection=[AssetKey(NAMES.features), AssetKey(NAMES.model)]
        )

    assert training.success
    assert scoring.opponents == [replaced]
    logged: dict[int, list[str]] = {logging.INFO: [], logging.WARNING: []}
    for entry in instance.all_logs(training.run_id):
        if entry.dagster_event is None and entry.level in logged:
            logged[entry.level].append(entry.user_message)
    return replaced, logged


def test_a_training_run_logs_the_platform_model_it_replaced_and_removed(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")
    write_desired_state(settings.serving_dir, DYNAMIC_HORIZON_FORECAST)

    replaced, logged = _train_a_winner_over_a_platform_model(
        job_defs, test_repo.engine, dagster_instance, monkeypatch
    )

    assert (
        f"{DYNAMIC_HORIZON_FORECAST}: removed the replaced platform model {replaced}, "
        "which never served"
    ) in logged[logging.INFO]
    assert logged[logging.WARNING] == []


def test_a_training_run_warns_why_the_platform_model_it_replaced_was_kept(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid desired state does not fail the run; its log says what to fix."""
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")
    settings.serving_dir.mkdir(parents=True)
    desired_state = settings.serving_dir / f"{DYNAMIC_HORIZON_FORECAST}.toml"
    desired_state.write_text("auto_train = 'yes'\n", encoding="utf-8")

    replaced, logged = _train_a_winner_over_a_platform_model(
        job_defs, test_repo.engine, dagster_instance, monkeypatch
    )

    (warning,) = logged[logging.WARNING]
    assert warning.startswith(
        f"{DYNAMIC_HORIZON_FORECAST}: kept the replaced platform model {replaced} "
        "for platform_model_cleanup_job: "
    )
    assert f"serving/{DYNAMIC_HORIZON_FORECAST}.toml" in warning


def test_a_platform_model_that_is_no_longer_servable_fails_the_run_before_the_gate(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opponent is stored, hashes to its name and would load; the result is judged against nothing."""
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    opponent = store_golden_artifact(
        settings.models_dir, DYNAMIC_HORIZON_FORECAST, max_horizon_hours=24
    )
    won = record_verdict(
        test_repo.engine, DYNAMIC_HORIZON_FORECAST, opponent, at=datetime(2026, 9, 1)
    )

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance, raise_on_error=False
        )

    assert not training.success
    failure = training.failure_data_for_node(NAMES.model)
    assert failure is not None and failure.error is not None and failure.error.cause is not None
    assert "ModelNotServableError" in failure.error.cause.message
    assert opponent in failure.error.cause.message
    assert "servability-horizon-too-short" in failure.error.cause.message
    assert GateVerdictStore(test_repo.engine).history(DYNAMIC_HORIZON_FORECAST) == (won,)
    stored = settings.models_dir / DYNAMIC_HORIZON_FORECAST
    assert [path.name for path in stored.iterdir()] == [opponent]


def test_model_materialization_keeps_the_model_hash_when_mlflow_is_unavailable(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )

    with patch(
        "shiro_mlops.pipelines.task_pipelines.log_training_run",
        side_effect=ConnectionError("MLflow is down"),
    ):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance
        )

    assert training.success
    assert training.output_for_node(NAMES.model)["run_id"] == "local_run"
    metadata = _latest_model_metadata(dagster_instance)
    assert metadata["model_sha256"] == MetadataValue.text(
        _gated_candidate(test_repo.engine).candidate_sha256
    )
    assert metadata["mlflow_model_version"] == MetadataValue.null()


def test_monitoring_replays_the_activated_platform_model_and_publishes_its_report(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Train, let the reconciler activate the winner, then monitor three hours after its cutoff.

    The replay window starts after the training cutoff, so monitoring this early scores
    only the first few origins. The report names the serving model and is published where
    the API reads it.
    """
    _trainable_task_definitions(test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch)
    tick = (trainable_load["datetime"].max() + pd.Timedelta(hours=1)).to_pydatetime()
    tags = scheduled_run_tags(
        _task_schedule(NAMES.training_schedule),
        tick.replace(tzinfo=TAIPEI),
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )
    winner = _train_with_n_estimators(test_repo, tmp_path, monkeypatch, 100, tags=tags)
    reconcile_tasks(
        platform_model_versions(test_repo.engine),
        {DYNAMIC_HORIZON_FORECAST: deployed_tasks()[DYNAMIC_HORIZON_FORECAST]},
        write=True,
    )
    stored = model_directory(
        settings.models_dir, DYNAMIC_HORIZON_FORECAST, winner["model_sha256"].value
    )
    cutoff = Declaration.from_json(
        (stored / DECLARATION_FILE).read_text(encoding="utf-8")
    ).training_cutoff
    monitoring_tick = cutoff + timedelta(hours=3, minutes=30)
    monitoring_tags = scheduled_run_tags(
        _task_schedule(NAMES.monitoring_schedule),
        monitoring_tick.replace(tzinfo=TAIPEI),
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )

    monitoring = (
        _task_job_definitions(test_repo, tmp_path)
        .resolve_job_def(NAMES.monitoring_job)
        .execute_in_process(instance=dagster_instance, tags=monitoring_tags)
    )

    assert monitoring.success
    report = monitoring.output_for_node(NAMES.monitoring)
    assert report == read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST)
    assert report["as_of"] == monitoring_tick.isoformat()
    assert report["serving"]["sha256"] == winner["model_sha256"].value
    assert report["serving"]["training_cutoff_age_hours"] == 3.5
    [serving] = report["evaluations"]
    assert (serving["target"], serving["sha256"]) == ("serving", winner["model_sha256"].value)
    assert serving["origins"] == 3
    assert serving["health_status"] in {"HEALTHY", "WARNING"}
    assert report["desired"]["outcome"] == "in_effect"
    assert report["track_record"]["pairs"] == 0


def test_monitoring_before_any_activation_reports_on_the_records_alone(
    test_repo: TimeSeriesRepository, dagster_instance, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    monitoring = (
        _task_job_definitions(test_repo, tmp_path)
        .resolve_job_def(NAMES.monitoring_job)
        .execute_in_process(instance=dagster_instance)
    )

    assert monitoring.success
    report = monitoring.output_for_node(NAMES.monitoring)
    assert (report["serving"], report["evaluations"], report["status"]) == (None, [], "HEALTHY")
    assert report["desired"]["outcome"] == "nothing_to_serve"


def test_an_unreadable_desired_state_fails_monitoring_and_publishes_no_report(
    test_repo: TimeSeriesRepository, dagster_instance, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report compares with the desired state, so without it there is none; the last one stays."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    definitions = _task_job_definitions(test_repo, tmp_path)
    monkeypatch.setattr(settings, "REPO_ROOT", tmp_path / "repo")

    with pytest.raises(ServingStateError, match=f"serving/{DYNAMIC_HORIZON_FORECAST}.toml"):
        definitions.resolve_job_def(NAMES.monitoring_job).execute_in_process(
            instance=dagster_instance
        )

    assert read_published_report(settings.monitoring_dir, DYNAMIC_HORIZON_FORECAST) is None


def _task_schedule(name: str) -> ScheduleDefinition:
    """The deployed dynamic horizon forecast schedule called ``name``."""
    pipeline = build_task_pipeline(deployed_tasks(), DYNAMIC_HORIZON_FORECAST)
    return next(schedule for schedule in pipeline.schedules if schedule.name == name)


def _persist_hours_after(repository: TimeSeriesRepository, tick: datetime, hours: int) -> datetime:
    """Persist ``hours`` derived hours after ``tick``, as if derived while the run was queued."""
    last_hour = tick.replace(tzinfo=None) + timedelta(hours=hours)
    write_derived_load(repository.engine, derived_hourly_load(hours, last_hour))
    return last_hour


def test_scheduled_training_reads_features_and_monitors_as_of_its_tick(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that starts late trains and reports on what was known at the tick, both from one as_of."""
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    last_hour_at_tick = trainable_load["datetime"].max()
    # 動態視界預報每日 00:00 訓練；tick 之後才入庫的小時不得進入這次訓練與監控。
    tick = (last_hour_at_tick + pd.Timedelta(hours=1)).to_pydatetime().replace(tzinfo=TAIPEI)
    tags = scheduled_run_tags(
        _task_schedule(NAMES.training_schedule),
        tick,
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )
    _persist_hours_after(test_repo, tick, hours=2)

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance, tags=tags
        )

    assert training.success
    assert training.output_for_node(NAMES.features)["datetime"].max() == last_hour_at_tick
    assert (
        training.output_for_node(NAMES.monitoring)["as_of"] == tick.replace(tzinfo=None).isoformat()
    )


def test_scheduled_monitoring_reports_as_of_its_tick(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        job_defs.resolve_job_def(NAMES.training_job).execute_in_process(instance=dagster_instance)
    last_hour_at_tick = trainable_load["datetime"].max()
    tick = (last_hour_at_tick + pd.Timedelta(minutes=30)).to_pydatetime().replace(tzinfo=TAIPEI)
    tags = scheduled_run_tags(
        _task_schedule(NAMES.monitoring_schedule),
        tick,
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )
    _persist_hours_after(test_repo, tick.replace(minute=0), hours=2)

    monitoring = job_defs.resolve_job_def(NAMES.monitoring_job).execute_in_process(
        instance=dagster_instance, tags=tags
    )

    assert monitoring.success
    report = monitoring.output_for_node(NAMES.monitoring)
    assert report["as_of"] == tick.replace(tzinfo=None).isoformat()


@pytest.mark.parametrize("reexecuted", [False, True], ids=["manual", "re-execution-of-tick-run"])
def test_training_without_a_scheduled_tick_reads_as_of_the_run_creation_time(
    test_repo: TimeSeriesRepository,
    trainable_load: pd.DataFrame,
    trainable_weather: CWAObservationBatch,
    dagster_instance,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    reexecuted: bool,
) -> None:
    """A re-execution copies the tick run's tags but runs later, so the tick is not its as_of."""
    job_defs = _trainable_task_definitions(
        test_repo, trainable_load, trainable_weather, tmp_path, monkeypatch
    )
    last_hour_at_tick = trainable_load["datetime"].max()
    tick = (last_hour_at_tick + pd.Timedelta(hours=1)).to_pydatetime().replace(tzinfo=TAIPEI)
    tick_tags = scheduled_run_tags(
        _task_schedule(NAMES.training_schedule),
        tick,
        dagster_instance,
        resources={"time_series_repo": test_repo},
    )
    tags = {**tick_tags, **REEXECUTION} if reexecuted else {}
    # 測試資料皆早於 run 建立時刻，所以建立時刻的 as_of 讀得到 tick 之後才入庫的小時。
    last_persisted_hour = _persist_hours_after(test_repo, tick, hours=2)

    with patch("shiro_mlops.pipelines.task_pipelines.log_training_run", return_value=TRACKED):
        training = job_defs.resolve_job_def(NAMES.training_job).execute_in_process(
            instance=dagster_instance, tags=tags
        )

    assert training.success
    assert training.output_for_node(NAMES.features)["datetime"].max() == last_persisted_hour
