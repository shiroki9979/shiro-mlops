"""Pytest shared fixtures."""

import tests.settings_isolation  # noqa: F401

# isort: split
import json
import os
import sqlite3
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from shiro_mlops.contracts.task_type import TaskModel, TrainingData
from shiro_mlops.core import database
from shiro_mlops.core.config import settings
from shiro_mlops.core.database import SQLITE_DEFAULT_SCHEMA, ensure_timescale_hypertables
from shiro_mlops.core.storage_time import register_sqlite_datetime_adapter
from shiro_mlops.data.cwa_client import CWAObservationBatch, CWAStationObservation
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.ml_tasks.artifact import platform_artifact
from shiro_mlops.ml_tasks.definition import require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task, deployed_tasks
from shiro_mlops.task_types import get_task_type
from tests.helpers import (
    ModelHost,
    create_legacy_load_table,
    model_host_on,
    override_task_policies,
    write_derived_load,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"

SQLITE_TEST_SCHEMA = SQLITE_DEFAULT_SCHEMA
# 以一日門檻取代 672 小時預設，讓排程與 smoke check 測試不需建立 28 日資料。
TEST_MIN_LOAD_HOURS = 24


def pytest_configure(config: pytest.Config) -> None:
    """Give each worker of a parallel run one maths thread; workers inherit the environment.

    LightGBM and BLAS otherwise start a thread per core in every worker, and the workers
    fight over the CPU until the run takes many times longer.
    """
    if config.getoption("numprocesses", None):
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


SQLITE_DATETIME_ADAPTER_KEY = (datetime, sqlite3.PrepareProtocol)


def _aware_utc_only_adapter() -> object:
    register_sqlite_datetime_adapter()
    storage_form = sqlite3.adapters[SQLITE_DATETIME_ADAPTER_KEY]

    def bind_aware_utc_only(value: datetime) -> object:
        if value.utcoffset() != timedelta(0):
            raise TypeError(
                f"SQLite bind {value!r} is not aware UTC; convert stored instants with "
                "shiro_mlops.core.storage_time (to_storage_time, half_open_window)"
            )
        return storage_form(value)

    return bind_aware_utc_only


@pytest.fixture(autouse=True, scope="session")
def reject_sqlite_binds_bypassing_storage_time() -> Generator[None, None, None]:
    """Fail any SQLite bind of a naive or non-UTC datetime for the whole session.

    Engines from ``get_timescale_engine`` re-register the production adapter, so the
    registration it calls is swapped for the guard's; bare ``create_engine`` engines see
    the session-wide adapter. MLflow and Dagster bind through typed SQLAlchemy columns,
    which hand SQLite strings, so the guard never sees their datetimes.
    """
    guard = _aware_utc_only_adapter()
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sqlite3.adapters, SQLITE_DATETIME_ADAPTER_KEY, guard)
        patch.setattr(
            database,
            "register_sqlite_datetime_adapter",
            lambda: sqlite3.register_adapter(datetime, guard),
        )
        yield


@pytest.fixture(autouse=True)
def mock_mlflow_offline_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[str, None, None]:
    """Ensure MLflow never hits external network endpoints in tests; use local SQLite store."""
    mlflow_db = tmp_path / "test_mlflow.db"
    uri = f"sqlite:///{mlflow_db}"
    dagster_dir = tmp_path / "dagster"
    dagster_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "MLFLOW_TRACKING_URI", uri)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("DAGSTER_HOME", str(dagster_dir))
    yield uri


@pytest.fixture(autouse=True)
def isolate_forecast_view_upload_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host bucket, AWS key or region must never turn a test's export or import into a real one."""
    for name in (
        "RAW_RESPONSES_S3_BUCKET",
        "DATA_AWS_ACCESS_KEY_ID",
        "DATA_AWS_SECRET_ACCESS_KEY",
        "FORECAST_VIEW_S3_BUCKET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def s3_import_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stack that imports raw responses: the bucket is set, and nothing but its name."""
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")


@pytest.fixture
def min_hours(monkeypatch: pytest.MonkeyPatch) -> int:
    """Lower every deployed task's training accumulation threshold and return the value."""
    for task_id in deployed_tasks():
        override_task_policies(monkeypatch, task_id, min_training_hours=TEST_MIN_LOAD_HOURS)
    return TEST_MIN_LOAD_HOURS


@pytest.fixture
def isolated_models_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point DATA_DIR at a temporary directory and return its (not yet created) model root."""
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    return settings.models_dir


@pytest.fixture
def model_host(isolated_models_dir: Path, sqlite_engine: Engine) -> ModelHost:
    """The model versions on the isolated DATA_DIR, with their records in the test database."""
    return model_host_on(sqlite_engine)


@pytest.fixture
def dagster_instance(tmp_path: Path) -> Generator:
    """Create an isolated, temporary DagsterInstance for test materializations."""
    from dagster import DagsterInstance

    temp_dir = tmp_path / "dagster_instance_dir"
    temp_dir.mkdir(parents=True, exist_ok=True)
    with DagsterInstance.local_temp(tempdir=str(temp_dir)) as instance:
        yield instance


@pytest.fixture
def sqlite_engine(tmp_path_factory: pytest.TempPathFactory) -> Generator[Engine, None, None]:
    """Create an isolated SQLite engine with canonical test schema derived from production DDL."""
    db_file = tmp_path_factory.mktemp("db") / "test_repo.db"
    engine = create_engine(f"sqlite:///{db_file}")
    ensure_timescale_hypertables(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def legacy_upgraded_engine(tmp_path: Path) -> Generator[Engine, None, None]:
    """An upgraded d015046-era database: one legacy row whose source is NULL."""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_upgraded.db'}")
    create_legacy_load_table(engine)
    ensure_timescale_hypertables(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def test_repo(sqlite_engine: Engine) -> TimeSeriesRepository:
    """Create an empty TimeSeriesRepository backed by the test engine."""
    return TimeSeriesRepository(engine=sqlite_engine)


@pytest.fixture
def populated_repo(
    sqlite_engine: Engine,
    taipower_raw_df: pd.DataFrame,
    cwa_observation_batch: CWAObservationBatch,
) -> TimeSeriesRepository:
    """Create and populate TimeSeriesRepository with fixture data."""
    repo = TimeSeriesRepository(engine=sqlite_engine)
    write_derived_load(repo.engine, taipower_raw_df)
    repo.cwa_weather_store.upsert_cwa_observation_batch(cwa_observation_batch)
    return repo


@pytest.fixture
def fitted_task_model(taipower_raw_df: pd.DataFrame, cwa_obs_df: pd.DataFrame) -> TaskModel:
    """Train the deployed dynamic horizon task on the fixture frames, declared as platform training would."""
    task = deployed_task(DYNAMIC_HORIZON_FORECAST)
    data = TrainingData(
        load=taipower_raw_df.assign(subject=task.subject),
        weather=cwa_obs_df[["datetime", *require_training(task).weather.fields]],
        validation_start=taipower_raw_df["datetime"].max() + pd.Timedelta(hours=1),
    )
    trained = get_task_type(require_training(task).task_type).train(
        require_training(task).params, data
    )
    return platform_artifact(task, trained.model, data, as_of=taipower_raw_df["datetime"].max())


@pytest.fixture
def taipower_raw_df() -> pd.DataFrame:
    """Load sample Taipower raw DataFrame."""
    with open(FIXTURES_DIR / "taipower_sample.json", encoding="utf-8") as f:
        data = json.load(f)
    df = pd.DataFrame(data)
    df["datetime"] = pd.to_datetime(df["datetime"])
    return df


@pytest.fixture
def cwa_obs_df() -> pd.DataFrame:
    """Load sample CWA weather observation DataFrame."""
    with open(FIXTURES_DIR / "cwa_obs_sample.json", encoding="utf-8") as f:
        data = json.load(f)
    df = pd.DataFrame(data)
    df["datetime"] = pd.to_datetime(df["datetime"])
    return df


@pytest.fixture
def cwa_observation_batch(cwa_obs_df: pd.DataFrame) -> CWAObservationBatch:
    """Build a canonical Taipei observation batch from the stable weather fixture."""
    return CWAObservationBatch(
        fetched_at=cwa_obs_df["datetime"].max().to_pydatetime(),
        missing_station_ids=(),
        raw_payload={"fixture": "cwa_obs_sample"},
        observations=tuple(
            CWAStationObservation(
                observed_at=row.datetime.to_pydatetime(),
                station_id="466920",
                station_name="臺北",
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
    )


@pytest.fixture
def cwa_forecast_df() -> pd.DataFrame:
    """Load sample CWA weather forecast DataFrame."""
    with open(FIXTURES_DIR / "cwa_forecast_sample.json", encoding="utf-8") as f:
        data = json.load(f)
    df = pd.DataFrame(data)
    df["datetime"] = pd.to_datetime(df["datetime"])
    return df
