"""Data freeze (凍結資料, ADR-0018 §2.2–§2.3): a read-only SQLite slice read through the same runner."""

import hashlib
import json
import sqlite3
import subprocess
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from shiro_mlops import freeze as freeze_module
from shiro_mlops.contracts.task_type import TaskModel
from shiro_mlops.core.config import settings
from shiro_mlops.core.schema_migrations import MIGRATIONS
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.issued_forecast_repository import IssuedForecastRepository
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.freeze import (
    FreezeChecksumError,
    FreezeManifest,
    FreezeSchemaError,
    freeze_data,
    manifest_path,
    open_freeze,
    open_freeze_regional_supply_demand,
    read_freeze_manifest,
)
from shiro_mlops.ml_tasks.definition import TaskDefinition, replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.runner import (
    TaskRuntime,
    check_task_ready,
    load_training_data,
    predict_task,
)
from shiro_mlops.raw_import.importer import import_raw_responses
from tests.helpers import (
    FIXTURE_FETCHED_AT,
    canonical_observation_batch,
    derived_hourly_load,
    forecast_release,
    hourly_load_with_weather,
    regional_supply_demand_snapshots,
    supply_demand_snapshot,
    task_runtime,
    township_forecast,
    train_declared,
    unit_generation_batch,
    write_derived_load,
)
from tests.raw_import_objects import LOCATIONS, objects_holding, one_object_of_every_source
from tests.scenarios.issued_import_state import FORECAST

LAST_HOUR = datetime(2026, 9, 20, 23, 0)
HOURS = 24 * 28
HORIZON_HOURS = 6
AS_OF = datetime(2026, 9, 20, 23, 30)
# 晚於 AS_OF 才寫入、但早於凍結：以 AS_OF 為知悉時間時不可見，以 AFTER_LATE_ROWS 為知悉時間時可見。
LATE_WRITE = datetime(2026, 9, 20, 23, 40)
AFTER_LATE_ROWS = datetime(2026, 9, 21, 0, 50)
GIT_REVISION = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def task() -> TaskDefinition:
    shipped = deployed_task(DYNAMIC_HORIZON_FORECAST)
    training = require_training(shipped)
    return replace_training(
        shipped,
        params=training.params.model_copy(
            update={"model": training.params.model.model_copy(update={"n_estimators": 20})}
        ),
        policies=training.policies.model_copy(update={"min_training_hours": HOURS}),
    )


@pytest.fixture
def source(test_repo: TimeSeriesRepository) -> TimeSeriesRepository:
    """Three weeks of load and observations, plus a load hour and a forecast version written late."""
    load, weather = hourly_load_with_weather(HOURS, LAST_HOUR)
    write_derived_load(test_repo.engine, load)
    test_repo.cwa_weather_store.upsert_cwa_observation_batch(
        canonical_observation_batch(weather.assign(location="Taipei"))
    )
    late_hour = LAST_HOUR + pd.Timedelta(hours=1)
    write_derived_load(
        test_repo.engine,
        pd.DataFrame({"datetime": [late_hour], "load_mw": [30500.0]}),
        known_at=LATE_WRITE,
    )
    test_repo.cwa_weather_store.upsert_cwa_forecast_releases(
        [
            forecast_release(
                datetime(2026, 9, 20, 23, 0),
                tuple(
                    township_forecast(
                        LAST_HOUR + pd.Timedelta(hours=hour), 30.0, relative_humidity_pct=70.0
                    )
                    for hour in range(1, HORIZON_HOURS + 2)
                ),
                fetched_at=LATE_WRITE,
            )
        ]
    )
    return test_repo


@pytest.fixture
def frozen(source: TimeSeriesRepository, tmp_path: Path) -> Path:
    return freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)


@pytest.fixture
def model(task: TaskDefinition, source: TimeSeriesRepository) -> TaskModel:
    return train_declared(task, task_runtime(source), as_of=AS_OF)


def _runtimes(source: TimeSeriesRepository, frozen: Path) -> tuple[TaskRuntime, TaskRuntime]:
    return task_runtime(source), open_freeze(frozen)


@pytest.mark.parametrize("as_of", [AS_OF, AFTER_LATE_ROWS])
def test_training_data_read_from_a_freeze_equals_the_source(
    task: TaskDefinition, source: TimeSeriesRepository, frozen: Path, as_of: datetime
) -> None:
    original, freeze = _runtimes(source, frozen)

    expected = load_training_data(task, original, as_of=as_of)
    actual = load_training_data(task, freeze, as_of=as_of)

    pd.testing.assert_frame_equal(actual.load, expected.load)
    pd.testing.assert_frame_equal(actual.weather, expected.weather)
    assert actual.validation_start == expected.validation_start


@pytest.mark.parametrize("as_of", [AS_OF, AFTER_LATE_ROWS])
def test_readiness_and_prediction_read_from_a_freeze_equal_the_source(
    task: TaskDefinition,
    source: TimeSeriesRepository,
    frozen: Path,
    model: TaskModel,
    as_of: datetime,
) -> None:
    original, freeze = _runtimes(source, frozen)

    expected = predict_task(task, model, original, as_of=as_of, horizon_hours=HORIZON_HOURS)
    actual = predict_task(task, model, freeze, as_of=as_of, horizon_hours=HORIZON_HOURS)

    assert check_task_ready(task, model, freeze, as_of=as_of) == check_task_ready(
        task, model, original, as_of=as_of
    )
    assert (actual.subject, actual.load_anchor, actual.mode) == (
        expected.subject,
        expected.load_anchor,
        expected.mode,
    )
    pd.testing.assert_frame_equal(actual.predictions, expected.predictions)
    pd.testing.assert_frame_equal(actual.weather, expected.weather)
    assert actual.inputs == expected.inputs


def _as_frozen_before_row_fetch_times(freeze: Path) -> Path:
    """``freeze`` as the program made it before migration 0013 (ADR-0018 keeps old freezes).

    It also lacks what came later: migrations 0014 and 0015 and the raw-response import's tables.
    """
    headers_that_always_had_one = {"raw_cwa_observation_batch", "raw_cwa_forecast_release"}
    connection = sqlite3.connect(freeze)
    with connection:
        added = connection.execute(
            "SELECT tables.name, columns.name FROM sqlite_master AS tables, "
            "pragma_table_info(tables.name) AS columns "
            "WHERE tables.type = 'table' AND columns.name LIKE '%fetched_at'"
        ).fetchall()
        for table, column in added:
            if table not in headers_that_always_had_one:
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        for table in (
            "raw_import_object",
            "raw_import_status",
            "raw_import_last_outcome",
            "hourly_load_import_marker",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("ALTER TABLE issued_forecast DROP COLUMN import_state")
        connection.execute("DELETE FROM schema_migration WHERE id >= '0013'")
    connection.close()
    manifest = json.loads(manifest_path(freeze).read_text(encoding="utf-8"))
    manifest["sha256"] = hashlib.sha256(freeze.read_bytes()).hexdigest()
    manifest_path(freeze).write_text(json.dumps(manifest), encoding="utf-8")
    return freeze


def test_a_freeze_made_before_row_fetch_times_reads_like_the_source(
    task: TaskDefinition, source: TimeSeriesRepository, model: TaskModel, tmp_path: Path
) -> None:
    source.regional_supply_demand_store.upsert(
        regional_supply_demand_snapshots(), fetched_at=FIXTURE_FETCHED_AT
    )
    frozen = freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)
    original, freeze = _runtimes(source, _as_frozen_before_row_fetch_times(frozen))

    expected_data = load_training_data(task, original, as_of=AFTER_LATE_ROWS)
    actual_data = load_training_data(task, freeze, as_of=AFTER_LATE_ROWS)
    expected = predict_task(task, model, original, as_of=AFTER_LATE_ROWS, horizon_hours=6)
    actual = predict_task(task, model, freeze, as_of=AFTER_LATE_ROWS, horizon_hours=6)

    pd.testing.assert_frame_equal(actual_data.load, expected_data.load)
    pd.testing.assert_frame_equal(actual_data.weather, expected_data.weather)
    pd.testing.assert_frame_equal(actual.predictions, expected.predictions)
    window = (datetime(2000, 1, 1), datetime(2100, 1, 1))
    assert open_freeze_regional_supply_demand(frozen).fetch_by_source_time(
        *window
    ) == source.regional_supply_demand_store.fetch_by_source_time(*window)


def _issued_forecasts(freeze: Path) -> IssuedForecastRepository:
    open_freeze(freeze)
    engine = create_engine(f"sqlite:///file:{freeze}?mode=ro&uri=true")
    return IssuedForecastRepository(engine, auto_init=False)


def test_a_freeze_carries_the_import_state_and_one_made_before_it_reads_as_none(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    source.issued_forecast_store.insert(DYNAMIC_HORIZON_FORECAST, FORECAST)

    frozen = freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)

    assert _issued_forecasts(frozen).fetch_latest(DYNAMIC_HORIZON_FORECAST) == FORECAST
    old = _as_frozen_before_row_fetch_times(frozen)
    assert _issued_forecasts(old).fetch_latest(DYNAMIC_HORIZON_FORECAST) == replace(
        FORECAST, import_state=None
    )


def _issued_forecast_columns(freeze: Path) -> set[str]:
    connection = sqlite3.connect(freeze)
    try:
        return {row[1] for row in connection.execute("PRAGMA table_info(issued_forecast)")}
    finally:
        connection.close()


def _as_frozen_before_issued_forecast_task_id(freeze: Path) -> Path:
    """``freeze`` as the program made it before migration 0016 named each issued forecast's task."""
    connection = sqlite3.connect(freeze)
    with connection:
        connection.execute("ALTER TABLE issued_forecast RENAME TO issued_forecast_with_task_id")
        connection.execute(
            """
            CREATE TABLE issued_forecast (
                issued_at TIMESTAMP NOT NULL,
                load_anchor TIMESTAMP NOT NULL,
                status VARCHAR(16) NOT NULL,
                model_sha256 VARCHAR(64) NOT NULL,
                mlflow_model_version VARCHAR(64),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                import_state TEXT,
                PRIMARY KEY (issued_at)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO issued_forecast (
                issued_at, load_anchor, status, model_sha256,
                mlflow_model_version, created_at, import_state
            )
            SELECT
                issued_at, load_anchor, status, model_sha256,
                mlflow_model_version, created_at, import_state
            FROM issued_forecast_with_task_id
            """
        )
        connection.execute("DROP TABLE issued_forecast_with_task_id")
        connection.execute(
            "ALTER TABLE issued_forecast_step RENAME TO issued_forecast_step_with_task_id"
        )
        connection.execute(
            """
            CREATE TABLE issued_forecast_step (
                issued_at TIMESTAMP NOT NULL,
                target_hour TIMESTAMP NOT NULL,
                predicted_load_mw DOUBLE PRECISION NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (issued_at, target_hour)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO issued_forecast_step (
                issued_at, target_hour, predicted_load_mw, created_at
            )
            SELECT issued_at, target_hour, predicted_load_mw, created_at
            FROM issued_forecast_step_with_task_id
            """
        )
        connection.execute("DROP TABLE issued_forecast_step_with_task_id")
        connection.execute(
            "DELETE FROM schema_migration WHERE id = '0016_add_issued_forecast_task_id'"
        )
    connection.close()
    manifest = json.loads(manifest_path(freeze).read_text(encoding="utf-8"))
    manifest["sha256"] = hashlib.sha256(freeze.read_bytes()).hexdigest()
    manifest["schema_migrations"] = [
        migration
        for migration in manifest["schema_migrations"]
        if migration != "0016_add_issued_forecast_task_id"
    ]
    manifest_path(freeze).write_text(json.dumps(manifest), encoding="utf-8")
    return freeze


def test_a_freeze_records_which_ml_task_issued_each_forecast(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    source.issued_forecast_store.insert(DYNAMIC_HORIZON_FORECAST, FORECAST)

    frozen = freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)

    assert "task_id" in _issued_forecast_columns(frozen)
    connection = sqlite3.connect(frozen)
    try:
        task_ids = {row[0] for row in connection.execute("SELECT task_id FROM issued_forecast")}
    finally:
        connection.close()
    assert task_ids == {DYNAMIC_HORIZON_FORECAST}


def test_a_freeze_made_before_issued_forecasts_named_their_task_still_opens(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    source.issued_forecast_store.insert(DYNAMIC_HORIZON_FORECAST, FORECAST)
    frozen = freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)
    old = _as_frozen_before_issued_forecast_task_id(frozen)
    identity = hashlib.sha256(old.read_bytes()).hexdigest()

    assert "task_id" not in _issued_forecast_columns(old)
    assert read_freeze_manifest(old).sha256 == identity
    open_freeze(old)
    assert hashlib.sha256(old.read_bytes()).hexdigest() == identity


def test_the_late_rows_change_what_is_known_so_the_round_trip_compares_both_views(
    task: TaskDefinition, frozen: Path, model: TaskModel
) -> None:
    """Guards the round trip against passing vacuously: the two as_of values see different inputs."""
    freeze = open_freeze(frozen)

    before = predict_task(task, model, freeze, as_of=AS_OF, horizon_hours=HORIZON_HOURS)
    after = predict_task(task, model, freeze, as_of=AFTER_LATE_ROWS, horizon_hours=HORIZON_HOURS)

    assert before.load_anchor == pd.Timestamp(LAST_HOUR)
    assert after.load_anchor == pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=1)


FROZEN_AT = datetime(2026, 9, 21, 1, 0)


def _frozen_clock() -> datetime:
    return FROZEN_AT


def test_a_runtime_over_a_freeze_cannot_write(frozen: Path) -> None:
    freeze = open_freeze(frozen)

    with pytest.raises(OperationalError, match="readonly"):
        freeze.hourly_actual_load.write(derived_hourly_load(1, datetime(2026, 9, 21, 1)))


def test_opening_a_freeze_whose_sha256_differs_from_its_manifest_raises(frozen: Path) -> None:
    with frozen.open("ab") as file:
        file.write(b"\0")

    with pytest.raises(FreezeChecksumError, match="SHA-256"):
        open_freeze(frozen)


def test_freezing_an_instant_already_frozen_raises_and_keeps_the_first_freeze(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    freezes = tmp_path / "freezes"
    first = freeze_data(source.engine, freezes, git_revision=GIT_REVISION, clock=_frozen_clock)
    original = (first.read_bytes(), manifest_path(first).read_bytes())
    write_derived_load(source.engine, pd.DataFrame({"datetime": [FROZEN_AT], "load_mw": [3e4]}))

    with pytest.raises(FileExistsError, match=FROZEN_AT.isoformat()):
        freeze_data(source.engine, freezes, git_revision="f" * 40, clock=_frozen_clock)

    assert (first.read_bytes(), manifest_path(first).read_bytes()) == original
    assert sorted(path.name for path in freezes.iterdir()) == [
        f"{FROZEN_AT.isoformat()}.json",
        f"{FROZEN_AT.isoformat()}.sqlite",
    ]


def test_rows_known_only_after_the_freeze_instant_are_not_frozen(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    after = FROZEN_AT + pd.Timedelta(seconds=1)
    write_derived_load(
        source.engine,
        pd.DataFrame({"datetime": [datetime(2026, 9, 21, 1)], "load_mw": [31000.0]}),
        known_at=after,
    )

    frozen = freeze_data(
        source.engine, tmp_path / "freezes", git_revision=GIT_REVISION, clock=_frozen_clock
    )

    series = open_freeze(frozen).hourly_actual_load.series(end=datetime.max, known_by=None)
    assert series["datetime"].max() == pd.Timestamp(LAST_HOUR) + pd.Timedelta(hours=1)


def _rows(freeze: Path, query: str) -> list[tuple]:
    connection = sqlite3.connect(f"file:{freeze}?mode=ro", uri=True)
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


@pytest.fixture
def source_with_every_dataset(source: TimeSeriesRepository) -> TimeSeriesRepository:
    """Also the tables a freeze leaves out, and an issued forecast."""
    source.regional_supply_demand_store.upsert(
        regional_supply_demand_snapshots(), fetched_at=FIXTURE_FETCHED_AT
    )
    source.supply_demand_store.upsert(supply_demand_snapshot(), fetched_at=FIXTURE_FETCHED_AT)
    source.unit_generation_store.upsert(unit_generation_batch(), fetched_at=FIXTURE_FETCHED_AT)
    source.issued_forecast_store.insert(
        DYNAMIC_HORIZON_FORECAST,
        IssuedForecast(
            issued_at=datetime(2026, 9, 20, 22, 10),
            load_anchor=datetime(2026, 9, 20, 21, 0),
            status=ForecastMode.NORMAL,
            model_sha256="a" * 64,
            mlflow_model_version=None,
            steps=(IssuedForecastStep(datetime(2026, 9, 20, 22, 0), 30000.0),),
        ),
    )
    return source


def test_only_regional_snapshots_keep_their_raw_payload(
    source_with_every_dataset: TimeSeriesRepository, tmp_path: Path
) -> None:
    frozen = freeze_data(
        source_with_every_dataset.engine, tmp_path / "freezes", git_revision=GIT_REVISION
    )

    assert _rows(frozen, "SELECT DISTINCT raw_payload IS NULL FROM raw_cwa_forecast_release") == [
        (1,)
    ]
    assert _rows(
        frozen,
        "SELECT DISTINCT raw_payload IS NULL FROM raw_taipower_regional_supply_demand_snapshot",
    ) == [(0,)]


def test_imported_rows_which_hold_no_whole_response_are_frozen(
    sqlite_engine: Engine, tmp_path: Path
) -> None:
    objects = objects_holding(one_object_of_every_source())
    import_raw_responses(sqlite_engine, objects, locations=LOCATIONS)

    frozen = freeze_data(
        sqlite_engine,
        tmp_path / "freezes",
        git_revision=GIT_REVISION,
        clock=lambda: datetime(2026, 12, 21),
    )

    counts = read_freeze_manifest(frozen).row_counts
    assert counts["raw_cwa_forecast_release"] == 2
    assert counts["raw_taipower_regional_supply_demand_snapshot"] == 2
    assert open_freeze_regional_supply_demand(frozen).fetch(datetime(2026, 12, 20, 9, 0))


def test_regional_snapshots_read_from_a_freeze_equal_the_source_and_cannot_be_written(
    source_with_every_dataset: TimeSeriesRepository, tmp_path: Path
) -> None:
    """Regional weights (lab.regional_weights) read the regional snapshots of a freeze."""
    frozen = freeze_data(
        source_with_every_dataset.engine, tmp_path / "freezes", git_revision=GIT_REVISION
    )
    window = (datetime(2000, 1, 1), datetime(2100, 1, 1))
    expected = source_with_every_dataset.regional_supply_demand_store.fetch_by_source_time(*window)

    regional = open_freeze_regional_supply_demand(frozen)

    assert expected
    assert regional.fetch_by_source_time(*window) == expected
    with pytest.raises(OperationalError, match="readonly"):
        regional.upsert(regional_supply_demand_snapshots(), fetched_at=FIXTURE_FETCHED_AT)


def test_opening_regional_snapshots_of_a_tampered_freeze_raises(frozen: Path) -> None:
    with frozen.open("ab") as file:
        file.write(b"\0")

    with pytest.raises(FreezeChecksumError, match="SHA-256"):
        open_freeze_regional_supply_demand(frozen)


def test_the_manifest_records_what_the_freeze_holds_and_leaves_out(
    source_with_every_dataset: TimeSeriesRepository, tmp_path: Path
) -> None:
    frozen = freeze_data(
        source_with_every_dataset.engine,
        tmp_path / "freezes",
        git_revision=GIT_REVISION,
        clock=lambda: datetime(2099, 1, 1, 8, 30, 15, 999999),
    )

    manifest = read_freeze_manifest(frozen)

    assert frozen.name == "2099-01-01T08:30:15.sqlite"
    assert manifest.frozen_at == datetime(2099, 1, 1, 8, 30, 15)
    assert manifest.git_revision == GIT_REVISION
    assert manifest.schema_migrations == tuple(migration.id for migration in MIGRATIONS)
    assert manifest.sha256 == hashlib.sha256(frozen.read_bytes()).hexdigest()
    assert manifest.row_counts == {
        "raw_taipower_load": HOURS + 1,
        "raw_taipower_regional_supply_demand_snapshot": 4,
        "raw_cwa_station_observation": HOURS,
        "raw_cwa_forecast_release": 1,
        "raw_cwa_township_forecast": HORIZON_HOURS + 1,
        "issued_forecast": 1,
        "issued_forecast_step": 1,
        "schema_migration": len(MIGRATIONS),
    }
    assert manifest.excluded_tables == (
        "activation",
        "gate_verdict",
        "hourly_load_import_marker",
        "legacy_cwa_weather",
        "model_handoff",
        "model_load",
        "raw_cwa_observation_batch",
        "raw_import_last_outcome",
        "raw_import_object",
        "raw_import_status",
        "raw_taipower_supply_demand_snapshot",
        "raw_taipower_unit_generation_batch",
        "raw_taipower_unit_generation_snapshot",
        "servability_report",
        "worktree_update",
    )
    assert manifest.excluded_columns == {"raw_cwa_forecast_release": ("raw_payload",)}
    for table in manifest.excluded_tables:
        assert _rows(frozen, f"SELECT COUNT(*) FROM {table}") == [(0,)]


def test_an_unverified_freeze_names_its_sources_in_the_manifest_and_opens(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    unverified = {"cwa_observation": "unreachable", "cwa_forecast_f_d0047_089": "inconsistent"}

    frozen = freeze_data(
        source.engine,
        tmp_path / "freezes",
        git_revision=GIT_REVISION,
        unverified_sources=unverified,
    )

    manifest = read_freeze_manifest(frozen)
    assert manifest.unverified_sources == unverified
    assert FreezeManifest.from_json(manifest.to_json()) == manifest
    open_freeze(frozen)


def test_a_manifest_written_before_unverified_freezes_existed_counts_as_verified(
    frozen: Path,
) -> None:
    document = json.loads(manifest_path(frozen).read_text(encoding="utf-8"))
    assert "unverified_sources" not in document

    assert read_freeze_manifest(frozen).unverified_sources == {}
    open_freeze(frozen)


def test_a_source_migrated_differently_from_this_program_is_not_frozen(
    source: TimeSeriesRepository, tmp_path: Path
) -> None:
    newest = MIGRATIONS[-1].id
    with source.engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migration WHERE id = :id"), {"id": newest})

    with pytest.raises(FreezeSchemaError, match=newest):
        freeze_data(source.engine, tmp_path / "freezes", git_revision=GIT_REVISION)

    assert list((tmp_path / "freezes").glob("*")) == []


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def test_the_command_writes_into_the_main_checkouts_data_dir_even_from_a_linked_worktree(
    source: TimeSeriesRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked worktree is removed once its PR merges, so its own data/ would lose the freeze."""
    main_checkout, worktree = tmp_path / "host", tmp_path / "worktree"
    _git(tmp_path, "init", "-q", "--initial-branch=main", str(main_checkout))
    (main_checkout / "README.md").write_text("host\n", encoding="utf-8")
    _git(main_checkout, "add", "README.md")
    _git(
        main_checkout,
        "-c",
        "user.name=Host",
        "-c",
        "user.email=host@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "init",
    )
    _git(main_checkout, "worktree", "add", "-q", "-b", "study", str(worktree))
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(settings, "DATA_DIR", Path("data"))
    connect = freeze_module.get_timescale_engine
    monkeypatch.setattr(
        freeze_module,
        "get_timescale_engine",
        lambda uri=None: source.engine if uri is None else connect(uri=uri),
    )

    assert freeze_module.main([]) == 0

    (frozen,) = (main_checkout / "data" / "lab" / "freezes").glob("*.sqlite")
    assert read_freeze_manifest(frozen).git_revision == _git(worktree, "rev-parse", "HEAD")
    assert not (worktree / "data").exists()
    open_freeze(frozen)
