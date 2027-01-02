"""Migration 0016 scenario: issued forecasts record the ML task they belong to."""

from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.schema_migrations import MIGRATIONS, apply_schema_migrations
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.forecast_track_record import (
    TrackRecordPair,
    compile_forecast_track_record,
    track_record_window,
)
from shiro_mlops.data.issued_forecast import IssuedForecast, IssuedForecastStep
from shiro_mlops.data.issued_forecast_repository import IssuedForecastRepository
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.weather_resolution import ForecastMode
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST
from tests.helpers import write_derived_load

MIGRATION_ID = "0016_add_issued_forecast_task_id"
_BEFORE = tuple(migration for migration in MIGRATIONS if migration.id < MIGRATION_ID)
FIRST_ISSUE = datetime(2026, 11, 19, 10, 15)
SECOND_ISSUE = datetime(2026, 11, 19, 11, 15)
CUTOFF = datetime(2026, 11, 20, 10, 0)
TARGET_HOURS = (datetime(2026, 11, 19, 11, 0), datetime(2026, 11, 19, 12, 0))
OTHER_TASK = "other_load_curve"


def existing_issues_belong_to_the_dynamic_horizon_forecast_and_keep_the_track_record(
    engine: Engine,
) -> None:
    """``engine`` holds the baseline DDL only; forecasts are issued before the task id exists."""
    apply_schema_migrations(engine, migrations=_BEFORE)
    _insert_pre_migration_issue(engine, FIRST_ISSUE, first_load_mw=30000.0)
    _insert_pre_migration_issue(engine, SECOND_ISSUE, first_load_mw=30100.0)
    write_derived_load(
        engine,
        pd.DataFrame({"datetime": list(TARGET_HOURS), "load_mw": [25000.0, 25100.0]}),
    )
    header_count, step_count = _row_counts(engine)
    before = compile_forecast_track_record(CUTOFF, _pairs_without_a_task_column(engine))

    ensure_timescale_hypertables(engine)
    ensure_timescale_hypertables(engine)

    assert _row_counts(engine) == (header_count, step_count)
    assert _task_ids(engine, "issued_forecast") == {DYNAMIC_HORIZON_FORECAST}
    assert _task_ids(engine, "issued_forecast_step") == {DYNAMIC_HORIZON_FORECAST}
    assert inspect(engine).get_pk_constraint("issued_forecast")["constrained_columns"] == [
        "task_id",
        "issued_at",
    ]
    assert inspect(engine).get_pk_constraint("issued_forecast_step")["constrained_columns"] == [
        "task_id",
        "issued_at",
        "target_hour",
    ]
    store = TimeSeriesRepository(engine=engine, auto_init=False).forecast_track_record_store
    after = compile_forecast_track_record(
        CUTOFF,
        store.fetch_pairs(
            DYNAMIC_HORIZON_FORECAST, track_record_window(CUTOFF), subject="nationwide"
        ),
    )
    assert after == before
    fetched = IssuedForecastRepository(engine, auto_init=False).fetch(
        DYNAMIC_HORIZON_FORECAST, FIRST_ISSUE
    )
    assert fetched is not None
    assert fetched.issued_at == FIRST_ISSUE
    assert fetched.steps[0].predicted_load_mw == 30000.0


def two_ml_tasks_keep_separate_issues_at_the_same_time(engine: Engine) -> None:
    store = IssuedForecastRepository(engine)
    first = _forecast(FIRST_ISSUE, first_load_mw=30000.0)
    second = _forecast(FIRST_ISSUE, first_load_mw=31000.0)

    assert store.insert(DYNAMIC_HORIZON_FORECAST, first) is True
    assert store.insert(OTHER_TASK, second) is True
    assert store.insert(DYNAMIC_HORIZON_FORECAST, second) is False

    assert store.fetch(DYNAMIC_HORIZON_FORECAST, FIRST_ISSUE) == first
    assert store.fetch(OTHER_TASK, FIRST_ISSUE) == second
    assert store.fetch_latest(DYNAMIC_HORIZON_FORECAST) == first
    assert store.fetch_latest(OTHER_TASK) == second
    assert store.exists(DYNAMIC_HORIZON_FORECAST, FIRST_ISSUE) is True
    assert store.exists(OTHER_TASK, FIRST_ISSUE) is True
    assert store.exists("missing_task", FIRST_ISSUE) is False


def _insert_pre_migration_issue(
    engine: Engine, issued_at: datetime, *, first_load_mw: float
) -> None:
    load_anchor = issued_at.replace(minute=0) - timedelta(hours=1)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO issued_forecast "
                "(issued_at, load_anchor, status, model_sha256, mlflow_model_version) "
                "VALUES (:issued_at, :load_anchor, 'normal', :model_sha256, NULL)"
            ),
            {
                "issued_at": to_storage_time(issued_at),
                "load_anchor": to_storage_time(load_anchor),
                "model_sha256": "a" * 64,
            },
        )
        connection.execute(
            text(
                "INSERT INTO issued_forecast_step (issued_at, target_hour, predicted_load_mw) "
                "VALUES (:issued_at, :target_hour, :predicted_load_mw)"
            ),
            [
                {
                    "issued_at": to_storage_time(issued_at),
                    "target_hour": to_storage_time(target_hour),
                    "predicted_load_mw": first_load_mw + index,
                }
                for index, target_hour in enumerate(TARGET_HOURS)
            ],
        )


def _forecast(issued_at: datetime, *, first_load_mw: float) -> IssuedForecast:
    load_anchor = issued_at.replace(minute=0) - timedelta(hours=1)
    return IssuedForecast(
        issued_at=issued_at,
        load_anchor=load_anchor,
        status=ForecastMode.NORMAL,
        model_sha256="a" * 64,
        mlflow_model_version=None,
        steps=tuple(
            IssuedForecastStep(target_hour, first_load_mw + index)
            for index, target_hour in enumerate(TARGET_HOURS)
        ),
    )


def _row_counts(engine: Engine) -> tuple[int, int]:
    with engine.connect() as connection:
        headers = connection.execute(text("SELECT COUNT(*) FROM issued_forecast")).scalar_one()
        steps = connection.execute(text("SELECT COUNT(*) FROM issued_forecast_step")).scalar_one()
    return int(headers), int(steps)


def _task_ids(engine: Engine, table: str) -> set[str]:
    with engine.connect() as connection:
        return set(connection.execute(text(f"SELECT DISTINCT task_id FROM {table}")).scalars())


def _pairs_without_a_task_column(engine: Engine) -> tuple[TrackRecordPair, ...]:
    """Pair issued steps with hourly load on the schema that predates the task id."""
    window = track_record_window(CUTOFF)
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                """
                SELECT step.issued_at, step.target_hour, step.predicted_load_mw, actual.load_mw
                FROM issued_forecast_step AS step
                JOIN raw_taipower_load AS actual ON actual.time = step.target_hour
                WHERE step.target_hour >= :start
                  AND step.target_hour < :end
                  AND step.target_hour > step.issued_at
                  AND actual.subject = 'nationwide'
                  AND actual.source = 'regional_snapshot_sum'
                ORDER BY step.target_hour, step.issued_at
                """
            ),
            {"start": to_storage_time(window.start), "end": to_storage_time(window.end)},
        ).mappings()
        return tuple(
            TrackRecordPair(
                issued_at=from_storage_time(row["issued_at"], column="issued_at"),
                target_hour=from_storage_time(row["target_hour"], column="target_hour"),
                predicted_load_mw=float(row["predicted_load_mw"]),
                actual_load_mw=float(row["load_mw"]),
            )
            for row in rows
        )
