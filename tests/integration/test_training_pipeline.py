"""Integration tests for the runner's training data and the full training pipeline."""

from pathlib import Path
from unittest.mock import patch

import pandas as pd
from dagster import build_asset_context, materialize
from sqlalchemy.engine import Engine

from shiro_mlops.contracts.task_type import TrainingData
from shiro_mlops.core.config import settings
from shiro_mlops.data.activation_store import ActivationStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.ml_tasks.runner import load_training_data
from shiro_mlops.pipelines.assets import CWA_SOURCE, raw_cwa_station_observation
from shiro_mlops.pipelines.task_pipelines import TaskPipelineNames, build_task_pipeline
from shiro_mlops.pipelines.tracking import TrackedRun
from tests.helpers import (
    FixtureCWASource,
    canonical_observation_batch,
    hourly_load_with_weather,
    insert_other_source_load_row,
    override_task_policies,
    task_runtime,
    write_derived_load,
)

# 夾具最後一筆負載為 2026-08-21 23:00；以明確 as_of 使訓練資料時間點可重現。
FIXTURE_AS_OF = pd.Timestamp("2026-08-22 00:00").to_pydatetime()
FULL_PIPELINE_LAST_HOUR = pd.Timestamp("2026-08-21 23:00").to_pydatetime()


def _training_data(
    repository: TimeSeriesRepository, monkeypatch, as_of=FIXTURE_AS_OF
) -> TrainingData:
    """Read training data through the runner with a threshold the fixture satisfies."""
    override_task_policies(monkeypatch, min_training_hours=1)
    return load_training_data(
        deployed_task(DYNAMIC_HORIZON_FORECAST), task_runtime(repository), as_of=as_of
    )


def _dynamic_horizon_forecast_assets():
    names = TaskPipelineNames(DYNAMIC_HORIZON_FORECAST)
    return [
        asset
        for asset in build_task_pipeline(deployed_tasks(), DYNAMIC_HORIZON_FORECAST).assets
        if asset.key.to_user_string() != names.issued_forecast
    ]


def test_training_data_excludes_other_load_provenance(
    test_repo: TimeSeriesRepository,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    monkeypatch,
) -> None:
    derived = taipower_raw_df.iloc[:3].copy()
    write_derived_load(test_repo.engine, derived)
    insert_other_source_load_row(
        test_repo.engine, derived["datetime"].iloc[1] + pd.Timedelta(minutes=30), 99999.0
    )
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(cwa_obs_df)
    )

    data = _training_data(test_repo, monkeypatch)

    assert len(data.load) == 3
    assert 99999.0 not in data.load["load_mw"].tolist()


def test_training_data_isolates_subject_and_weather_reference_point(
    sqlite_engine: Engine,
    taipower_raw_df: pd.DataFrame,
    cwa_obs_df: pd.DataFrame,
    monkeypatch,
):
    """Only the task's subject trains, and weather comes only from its reference point."""
    repo = TimeSeriesRepository(engine=sqlite_engine)
    write_derived_load(repo.engine, taipower_raw_df)
    repo.cwa_weather_store.upsert_cwa_observation_batch(canonical_observation_batch(cwa_obs_df))

    north_load = taipower_raw_df.copy()
    north_load["load_mw"] = north_load["load_mw"] * 0.6
    write_derived_load(repo.engine, north_load, subject="north")

    kh_weather = cwa_obs_df.copy()
    kh_weather["temperature"] = kh_weather["temperature"] + 30.0
    kh_weather["location"] = "Kaohsiung"
    repo.cwa_weather_store.upsert_cwa_observation_batch(canonical_observation_batch(kh_weather))

    data = _training_data(repo, monkeypatch)

    assert set(data.load["subject"]) == {"nationwide"}
    assert data.load["load_mw"].tolist() == taipower_raw_df["load_mw"].tolist()
    assert data.weather["temperature"].max() <= cwa_obs_df["temperature"].max()


def test_training_data_excludes_rows_after_as_of(sqlite_engine: Engine, monkeypatch) -> None:
    """Training reads only target rows known at ``as_of`` and derives its window from them."""
    repository = TimeSeriesRepository(engine=sqlite_engine)
    source_load = pd.DataFrame(
        [
            {"datetime": "2026-08-20 00:00:00", "load_mw": 100.0, "subject": "nationwide"},
            {"datetime": "2026-08-20 01:00:00", "load_mw": 200.0, "subject": "nationwide"},
            {"datetime": "2026-08-21 00:00:00", "load_mw": 9999.0, "subject": "nationwide"},
        ]
    )
    source_weather = pd.DataFrame(
        [
            {
                "datetime": moment,
                "temperature": 30.0,
                "relative_humidity": 70.0,
                "location": "Taipei",
            }
            for moment in source_load["datetime"]
        ]
    )
    write_derived_load(repository.engine, source_load)
    repository.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(source_weather)
    )

    data = _training_data(repository, monkeypatch, as_of=pd.Timestamp("2026-08-20 12:00"))

    assert data.load["datetime"].max() == pd.Timestamp("2026-08-20 01:00:00")
    assert 9999.0 not in data.load["load_mw"].tolist()
    assert data.weather["datetime"].max() == pd.Timestamp("2026-08-20 01:00:00")


def test_full_dagster_mlops_pipeline_materialization(
    sqlite_engine: Engine,
    dagster_instance,
    tmp_path: Path,
    monkeypatch,
):
    """Verify full Dagster pipeline executes end-to-end from ingestion to monitoring offline and fast."""
    # 24 天：lag 168 先吃掉 7 天，再保留 14 天驗證窗，剩下的才是擬合列。
    load, weather = hourly_load_with_weather(24 * 24, FULL_PIPELINE_LAST_HOUR)
    repository = TimeSeriesRepository(engine=sqlite_engine)
    raw_cwa_station_observation(
        build_asset_context(
            resources={
                "time_series_repo": repository,
                CWA_SOURCE: FixtureCWASource(
                    canonical_observation_batch(weather.assign(location="Taipei"))
                ),
            }
        )
    )
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    override_task_policies(monkeypatch, min_training_hours=len(load))
    repo = TimeSeriesRepository(engine=sqlite_engine)

    write_derived_load(repo.engine, load)

    with patch(
        "shiro_mlops.pipelines.task_pipelines.log_training_run",
        return_value=TrackedRun(run_id="test_run_123", model_version="1"),
    ):
        res = materialize(
            assets=_dynamic_horizon_forecast_assets(),
            resources={"time_series_repo": repo},
            instance=dagster_instance,
        )

    assert res.success
    # 手動 run 以現在時刻為 as_of，遠晚於資料：評估窗沒有起點，判定待定，結果不安裝。
    model = res.output_for_node(TaskPipelineNames(DYNAMIC_HORIZON_FORECAST).model)
    assert (model["gate_verdict"], model["model_path"]) == ("inconclusive", None)
    assert ActivationStore(sqlite_engine).latest(DYNAMIC_HORIZON_FORECAST) is None
    assert not (tmp_path / "model.joblib").exists()

    report = res.output_for_node(TaskPipelineNames(DYNAMIC_HORIZON_FORECAST).monitoring)
    assert (report["serving"], report["status"]) == (None, "HEALTHY")
