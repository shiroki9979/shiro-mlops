"""Unit tests for TimescaleDB configuration, DDL initialization, and database helpers."""

import re
from importlib.resources import files
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import Settings
from shiro_mlops.core.database import (
    SQLITE_DEFAULT_SCHEMA,
    convert_timescale_ddl_to_sqlite,
    get_sqlite_schema,
    get_timescale_engine,
    get_timescale_init_ddl,
    init_db,
    split_sql_statements,
)
from tests.helpers import (
    create_legacy_load_table,
    create_location_keyed_load_table,
    derived_load_series,
    write_derived_load,
)
from tests.scenarios.cwa_header_upgrade import (
    assert_header_status_is_dropped_repeatably,
    header_columns,
)


def test_settings_timescaledb_defaults():
    """Verify default TimescaleDB configuration settings and URI formatting."""
    settings = Settings()
    assert settings.TIMESCALE_HOST == "localhost"
    assert settings.TIMESCALE_PORT == 5432
    assert settings.TIMESCALE_DB == "shiro_timeseries"
    assert settings.TIMESCALE_USER == "postgres"
    assert settings.TIMESCALE_PASSWORD == "postgrespassword"
    assert (
        settings.timescale_uri
        == "postgresql+psycopg2://postgres:postgrespassword@localhost:5432/shiro_timeseries"
    )


def test_database_contract_consistency():
    """Verify TimescaleDB database name is unified across config, compose, and .env.example."""
    settings = Settings()
    expected_db = "shiro_timeseries"
    assert settings.TIMESCALE_DB == expected_db

    env_example = Path(".env.example").read_text(encoding="utf-8")
    assert f"TIMESCALE_DB={expected_db}" in env_example

    compose_content = Path("docker/docker-compose.yml").read_text(encoding="utf-8")
    assert f"POSTGRES_DB: {expected_db}" in compose_content
    assert f"/{expected_db}" in compose_content


def test_cwa_api_key_is_available_to_runtime_services() -> None:
    """Verify the CWA API key placeholder and Compose interpolation are wired safely."""
    env_example = Path(".env.example").read_text(encoding="utf-8")
    compose_content = Path("docker/docker-compose.yml").read_text(encoding="utf-8")
    makefile = Path("Makefile").read_text(encoding="utf-8")

    assert "CWA_API_KEY=" in env_example
    assert "CWA_API_KEY: ${CWA_API_KEY:-}" in compose_content
    assert "docker compose --env-file .env -f docker/docker-compose.yml up -d" in makefile


def test_settings_timescaledb_env_override(monkeypatch):
    """Verify environment variables override TimescaleDB settings."""
    monkeypatch.setenv("TIMESCALE_HOST", "timescale.internal")
    monkeypatch.setenv("TIMESCALE_PORT", "5433")
    monkeypatch.setenv("TIMESCALE_DB", "shiro_timeseries")
    monkeypatch.setenv("TIMESCALE_USER", "shiro_user")
    monkeypatch.setenv("TIMESCALE_PASSWORD", "secret123")

    settings = Settings()
    assert settings.TIMESCALE_HOST == "timescale.internal"
    assert settings.TIMESCALE_PORT == 5433
    assert settings.TIMESCALE_DB == "shiro_timeseries"
    assert settings.TIMESCALE_USER == "shiro_user"
    assert settings.TIMESCALE_PASSWORD == "secret123"
    assert (
        settings.timescale_uri
        == "postgresql+psycopg2://shiro_user:secret123@timescale.internal:5433/shiro_timeseries"
    )


def test_timescale_init_ddl_content():
    """Verify TimescaleDB DDL contains required table schemas, primary keys, and hypertables."""
    ddl = get_timescale_init_ddl()

    assert "CREATE EXTENSION IF NOT EXISTS timescaledb" in ddl
    assert "raw_taipower_load" in ddl
    assert "legacy_cwa_weather" in ddl
    assert "raw_taipower_supply_demand_snapshot" in ddl
    assert "raw_taipower_regional_supply_demand_snapshot" in ddl
    assert "raw_taipower_unit_generation_snapshot" in ddl

    # Verify primary keys
    assert "PRIMARY KEY (time, subject)" in ddl
    assert "PRIMARY KEY (observed_at)" in ddl
    assert "PRIMARY KEY (observed_at, region)" in ddl
    assert "PRIMARY KEY (observed_at, unit_type, unit_name)" in ddl

    # Verify 7-day chunk intervals
    assert "chunk_time_interval => INTERVAL '7 days'" in ddl
    assert "create_hypertable" in ddl
    assert "'raw_taipower_load'" in ddl
    assert "'legacy_cwa_weather'" in ddl
    assert "'raw_taipower_supply_demand_snapshot'" in ddl
    assert "'raw_taipower_regional_supply_demand_snapshot'" in ddl
    assert "'raw_taipower_unit_generation_snapshot'" in ddl


def test_timescale_init_ddl_file_not_found(tmp_path):
    """Verify get_timescale_init_ddl raises FileNotFoundError for missing path."""
    non_existent = tmp_path / "non_existent.sql"
    with pytest.raises(FileNotFoundError, match="DDL initialization script not found"):
        get_timescale_init_ddl(sql_path=non_existent)


PACKAGED_INIT_SQL = files("shiro_mlops.core").joinpath("sql", "01_init_hypertables.sql")
COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker" / "docker-compose.yml"


def test_init_ddl_ships_inside_the_installed_package():
    """API 映像只複製 src/，DDL 須隨套件安裝才讀得到，不依賴 repo 目錄結構（#112）。"""
    assert PACKAGED_INIT_SQL.is_file()
    assert get_timescale_init_ddl() == PACKAGED_INIT_SQL.read_text(encoding="utf-8")


def test_postgres_init_mounts_the_packaged_ddl():
    """資料庫容器首次初始化與應用程式共用同一份 DDL，避免兩份檔案漂移。"""
    compose = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "../src/shiro_mlops/core/sql:/docker-entrypoint-initdb.d:ro" in compose


def test_packaged_init_sql_contains_valid_ddl():
    """Verify the packaged 01_init_hypertables.sql contains the expected table DDL."""
    sql_content = PACKAGED_INIT_SQL.read_text(encoding="utf-8")
    assert "raw_taipower_load" in sql_content
    assert "raw_cwa_forecast_release" in sql_content
    assert "raw_cwa_township_forecast" in sql_content
    assert "raw_cwa_observation_batch" in sql_content
    assert "legacy_cwa_weather" in sql_content
    assert "raw_taipower_supply_demand_snapshot" in sql_content
    assert "raw_taipower_regional_supply_demand_snapshot" in sql_content
    assert "raw_taipower_unit_generation_snapshot" in sql_content
    assert "PRIMARY KEY (time, subject)" in sql_content
    assert "PRIMARY KEY (observed_at)" in sql_content
    assert "PRIMARY KEY (observed_at, region)" in sql_content
    assert "PRIMARY KEY (observed_at, unit_type, unit_name)" in sql_content
    assert "INTERVAL '7 days'" in sql_content


def test_get_timescale_engine(tmp_path):
    """Verify get_timescale_engine returns a SQLAlchemy Engine instance."""
    engine = get_timescale_engine(uri=f"sqlite:///{tmp_path / 'test_engine.db'}")
    assert isinstance(engine, Engine)
    engine.dispose()


def test_init_db_executes_ddl(tmp_path):
    """Verify init_db creates the load table and its provenance column."""
    engine = create_engine(f"sqlite:///{tmp_path / 'initialized.db'}")
    try:
        init_db(engine)

        assert "raw_taipower_load" in inspect(engine).get_table_names()
        assert "source" in {
            column["name"] for column in inspect(engine).get_columns("raw_taipower_load")
        }
    finally:
        engine.dispose()


def test_init_db_executes_create_table_after_comment_with_semicolon(tmp_path):
    """A semicolon in a SQL line comment cannot split schema initialization or skip the next table."""
    custom_ddl = """
    -- 僅為稽核保留；canonical 消費端使用下方的測站觀測資料。
    CREATE TABLE IF NOT EXISTS raw_cwa_forecast_release (
        dataset_id TEXT NOT NULL,
        issued_at TIMESTAMP NOT NULL,
        PRIMARY KEY (dataset_id, issued_at)
    );
    """
    custom_sql_file = tmp_path / "comment_semicolon.sql"
    custom_sql_file.write_text(custom_ddl, encoding="utf-8")

    engine = create_engine(f"sqlite:///{tmp_path / 'comment_semicolon.db'}")
    try:
        init_db(engine=engine, sql_path=custom_sql_file)

        assert "raw_cwa_forecast_release" in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_init_db_with_sqlite_custom_ddl(tmp_path):
    """Verify init_db correctly executes custom multi-statement DDL on a real SQLite engine."""
    custom_ddl = (
        "CREATE TABLE test_table (id INTEGER PRIMARY KEY, name TEXT);"
        "INSERT INTO test_table (id, name) VALUES (1, 'sample');"
    )
    custom_sql_file = tmp_path / "test.sql"
    custom_sql_file.write_text(custom_ddl, encoding="utf-8")

    engine = create_engine(f"sqlite:///{tmp_path / 'custom_ddl.db'}")
    try:
        init_db(engine=engine, sql_path=custom_sql_file)

        inspector = inspect(engine)
        assert "test_table" in inspector.get_table_names()
    finally:
        engine.dispose()


def test_timescale_ddl_contains_migrate_data():
    """Verify TimescaleDB DDL specifies migrate_data => TRUE for existing volumes."""
    content = PACKAGED_INIT_SQL.read_text(encoding="utf-8")
    assert "migrate_data => TRUE" in content
    # Ensure hypertables have migrate_data set
    assert content.count("migrate_data => TRUE") >= 5


BASELINE_STATEMENT = re.compile(
    r"(CREATE EXTENSION IF NOT EXISTS|CREATE TABLE IF NOT EXISTS|SELECT create_hypertable\()",
    re.IGNORECASE,
)


def test_baseline_ddl_only_creates_what_is_missing():
    """每次啟動都執行基線；改動既有表的語句會在每次啟動時鎖住那張表（#374）。

    例如 ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` 即使欄位已存在也取 ACCESS EXCLUSIVE，
    所以對既有表的變更只能寫成遷移（ADR-0017）。
    """
    for statement in split_sql_statements(get_timescale_init_ddl()):
        assert BASELINE_STATEMENT.match(statement), statement
        if statement.upper().startswith("SELECT"):
            assert "if_not_exists => TRUE" in statement, statement


def test_ensure_timescale_hypertables_creates_tables_and_is_idempotent(tmp_path):
    """Verify ensure_timescale_hypertables creates tables and preserves data across repeated calls."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    db_path = tmp_path / "persistent_volume.db"
    engine = create_engine(f"sqlite:///{db_path}")

    try:
        # 1. Initial creation
        ensure_timescale_hypertables(engine)
        inspector = inspect(engine)
        tables = inspector.get_table_names()
        assert "raw_taipower_load" in tables
        assert "legacy_cwa_weather" in tables
        assert "raw_taipower_supply_demand_snapshot" in tables
        assert "raw_taipower_regional_supply_demand_snapshot" in tables
        assert "raw_taipower_unit_generation_snapshot" in tables

        # 2. Populate existing volume with data
        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO raw_taipower_load (time, subject, load_mw, source) "
                    "VALUES ('2026-08-20 00:00:00', 'nationwide', 26500.0, 'regional_snapshot_sum')"
                )
            )
            conn.commit()

        # 3. Simulate upgrade/restart on existing volume
        ensure_timescale_hypertables(engine)
        ensure_timescale_hypertables(engine)

        # 4. Verify existing data preserved and not corrupted or duplicated
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT * FROM raw_taipower_load")).fetchall()
            assert len(rows) == 1
            assert rows[0][1] == "nationwide"
            assert rows[0][2] == 26500.0
    finally:
        engine.dispose()


def test_ensure_timescale_hypertables_moves_old_weather_rows_to_legacy_storage(tmp_path) -> None:
    """An existing ambiguous weather table must not survive as a canonical-looking source."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_weather.db'}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    """
                    CREATE TABLE raw_cwa_weather (
                        time TIMESTAMP NOT NULL,
                        location VARCHAR(64) NOT NULL,
                        temperature DOUBLE PRECISION,
                        relative_humidity DOUBLE PRECISION,
                        created_at TIMESTAMP,
                        PRIMARY KEY (time, location)
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO raw_cwa_weather (time, location, temperature, relative_humidity)
                    VALUES ('2026-08-20 00:00:00', 'Unknown', 27.0, 80.0)
                    """
                )
            )

        ensure_timescale_hypertables(engine)

        inspector = inspect(engine)
        assert "raw_cwa_weather" not in inspector.get_table_names()
        assert "legacy_cwa_weather" in inspector.get_table_names()
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT location FROM legacy_cwa_weather")).fetchall()
        assert rows == [("Unknown",)]
    finally:
        engine.dispose()


def test_fresh_schema_requires_taipower_load_source(tmp_path) -> None:
    """Every load row in a fresh database records its derivation source."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh_load.db'}")
    try:
        ensure_timescale_hypertables(engine)

        columns = {
            column["name"]: column for column in inspect(engine).get_columns("raw_taipower_load")
        }
        assert columns["source"]["nullable"] is False
    finally:
        engine.dispose()


def test_existing_taipower_load_table_gains_source_column_without_touching_rows(
    tmp_path,
) -> None:
    """Schema migration preserves legacy rows with NULL source so operators can identify d015046 data."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_load.db'}")
    try:
        create_legacy_load_table(engine)

        ensure_timescale_hypertables(engine)
        ensure_timescale_hypertables(engine)

        column_names = {
            column["name"] for column in inspect(engine).get_columns("raw_taipower_load")
        }
        assert "source" in column_names
        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT load_mw, source FROM raw_taipower_load")
            ).fetchall()
        assert rows == [(26500.0, None)]
    finally:
        engine.dispose()


def test_fresh_schema_keys_taipower_load_by_prediction_subject(tmp_path) -> None:
    """A fresh load table keys the series by prediction subject without a location column."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh_subject.db'}")
    try:
        ensure_timescale_hypertables(engine)

        inspector = inspect(engine)
        column_names = {column["name"] for column in inspector.get_columns("raw_taipower_load")}
        assert "subject" in column_names
        assert "location" not in column_names
        primary_key = inspector.get_pk_constraint("raw_taipower_load")["constrained_columns"]
        assert primary_key == ["time", "subject"]
    finally:
        engine.dispose()


def test_existing_location_keyed_load_migrates_to_nationwide_subject_repeatably(
    tmp_path,
) -> None:
    """Repeated migration converts legacy location='Taipei' load to subject='nationwide'."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'location_keyed_load.db'}")
    try:
        create_location_keyed_load_table(engine)

        ensure_timescale_hypertables(engine)
        ensure_timescale_hypertables(engine)

        inspector = inspect(engine)
        column_names = {column["name"] for column in inspector.get_columns("raw_taipower_load")}
        assert "location" not in column_names
        primary_key = inspector.get_pk_constraint("raw_taipower_load")["constrained_columns"]
        assert primary_key == ["time", "subject"]
        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT subject, load_mw, source FROM raw_taipower_load ORDER BY time")
            ).fetchall()
        assert rows == [
            ("nationwide", 26500.0, "regional_snapshot_sum"),
            ("nationwide", 26600.0, "regional_snapshot_sum"),
        ]
    finally:
        engine.dispose()


def test_pre_provenance_load_table_gains_source_and_subject_together(tmp_path) -> None:
    """Migration adds source and subject to d015046-era tables while marking legacy rows with NULL source."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'pre_provenance.db'}")
    try:
        create_legacy_load_table(engine)

        ensure_timescale_hypertables(engine)

        with engine.connect() as connection:
            rows = connection.execute(
                text("SELECT subject, load_mw, source FROM raw_taipower_load")
            ).fetchall()
        assert rows == [("nationwide", 26500.0, None)]
    finally:
        engine.dispose()


def test_fresh_schema_has_no_cwa_header_status_column(tmp_path) -> None:
    """New CWA batch and release headers carry the missing list without a status column."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh_cwa_headers.db'}")
    try:
        ensure_timescale_hypertables(engine)

        assert header_columns(engine, "raw_cwa_observation_batch") == [
            "fetched_at",
            "missing_station_ids",
            "raw_payload",
            "created_at",
        ]
        assert header_columns(engine, "raw_cwa_forecast_release") == [
            "dataset_id",
            "issued_at",
            "source_updated_at",
            "fetched_at",
            "missing_geocodes",
            "raw_payload",
            "created_at",
        ]
    finally:
        engine.dispose()


def test_fresh_schema_keeps_unit_generation_responses_in_the_batch_header(tmp_path) -> None:
    """New unit rows carry no response; each slot's response lives once in the batch header."""
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'fresh_unit_generation.db'}")
    try:
        ensure_timescale_hypertables(engine)

        assert header_columns(engine, "raw_taipower_unit_generation_batch") == [
            "observed_at",
            "raw_payload",
            "created_at",
            "fetched_at",
        ]
        assert "raw_payload" not in header_columns(engine, "raw_taipower_unit_generation_snapshot")
    finally:
        engine.dispose()


def test_existing_cwa_headers_lose_status_column_repeatably(tmp_path) -> None:
    from shiro_mlops.core.database import ensure_timescale_hypertables

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy_cwa_headers.db'}")
    try:
        ensure_timescale_hypertables(engine)

        assert_header_status_is_dropped_repeatably(engine)
    finally:
        engine.dispose()


def test_repository_auto_init_on_existing_volume(tmp_path):
    """Verify TimeSeriesRepository auto_init smoothly handles fresh and existing database volumes."""
    from shiro_mlops.data.repository import TimeSeriesRepository

    db_path = tmp_path / "repo_volume.db"
    engine = create_engine(f"sqlite:///{db_path}")

    try:
        # Launch repo against fresh volume
        repo1 = TimeSeriesRepository(engine=engine, auto_init=True)
        sample_df = pd.DataFrame([{"datetime": "2026-08-20 00:00:00", "load_mw": 30000.0}])
        write_derived_load(repo1.engine, sample_df)

        # Launch new repo instance against existing volume (service reboot)
        repo2 = TimeSeriesRepository(engine=engine, auto_init=True)
        persisted = derived_load_series(repo2.engine)
        assert len(persisted) == 1
        assert persisted.iloc[0]["load_mw"] == 30000.0
    finally:
        engine.dispose()


def test_repository_auto_init_false_does_not_initialize_schema(tmp_path):
    """Verify externally managed schemas are untouched when auto initialization is disabled."""
    from shiro_mlops.data.repository import TimeSeriesRepository

    engine = create_engine(f"sqlite:///{tmp_path / 'externally_managed.db'}")
    try:
        TimeSeriesRepository(engine=engine, auto_init=False)

        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


def test_convert_timescale_ddl_to_sqlite_statements():
    """Verify TimescaleDB DDL is cleanly converted to SQLite compatible DDL."""
    ddl = """
    -- Extension
    CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

    -- Table
    CREATE TABLE IF NOT EXISTS test_snapshot (
        observed_at TIMESTAMPTZ NOT NULL,
        data JSONB NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (observed_at)
    );

    SELECT create_hypertable('test_snapshot', 'observed_at');
    """
    stmts = convert_timescale_ddl_to_sqlite(ddl)
    assert len(stmts) == 1
    stmt = stmts[0]
    assert "CREATE TABLE IF NOT EXISTS test_snapshot" in stmt
    assert "observed_at TIMESTAMP NOT NULL" in stmt
    assert "data TEXT NOT NULL" in stmt
    assert "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP" in stmt
    assert "PRIMARY KEY (observed_at)" in stmt
    assert "timescaledb" not in stmt
    assert "create_hypertable" not in stmt


def test_sqlite_and_timescale_schema_parity(tmp_path):
    """Verify SQLite schema dynamically derived from 01_init_hypertables.sql has 100% parity.

    Only the baseline runs: migrations change tables after it (ADR-0017), so the schema they
    leave is compared with TimescaleDB's by
    tests/integration/test_data_explorer_timescaledb_schema_migrations.py instead.
    """
    import re

    from shiro_mlops.core.database import convert_timescale_ddl_to_sqlite

    db_path = tmp_path / "parity.db"
    engine = create_engine(f"sqlite:///{db_path}")

    try:
        with engine.begin() as connection:
            for statement in convert_timescale_ddl_to_sqlite(get_timescale_init_ddl()):
                connection.execute(text(statement))
        inspector = inspect(engine)
        sqlite_tables = set(inspector.get_table_names())

        ddl = get_timescale_init_ddl()
        table_matches = re.findall(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_]+)\s*\((.*?)\);",
            ddl,
            re.DOTALL | re.IGNORECASE,
        )
        assert len(table_matches) >= 5

        for table_name, body in table_matches:
            # 1. Verify table exists in SQLite
            assert table_name in sqlite_tables, f"Table {table_name} missing in SQLite"

            # 2. Verify Primary Key constraints match
            pk_match = re.search(r"PRIMARY\s+KEY\s*\((.*?)\)", body, re.IGNORECASE)
            assert pk_match, f"No PRIMARY KEY found in DDL for {table_name}"
            expected_pk = [col.strip() for col in pk_match.group(1).split(",")]
            actual_pk = inspector.get_pk_constraint(table_name)["constrained_columns"]
            assert expected_pk == actual_pk, (
                f"PK mismatch for {table_name}: {expected_pk} vs {actual_pk}"
            )

            # 3. Verify ALL columns and NOT NULL constraints across all tables
            db_cols = {c["name"]: c for c in inspector.get_columns(table_name)}
            for line in body.splitlines():
                line = line.strip().rstrip(",")
                if not line or line.upper().startswith("PRIMARY KEY"):
                    continue
                parts = line.split()
                col_name = parts[0]
                assert col_name in db_cols, f"Column {col_name} missing from table {table_name}"
                is_not_null = "NOT NULL" in line.upper()
                assert (not db_cols[col_name]["nullable"]) == is_not_null, (
                    f"Nullability mismatch for {table_name}.{col_name}"
                )
    finally:
        engine.dispose()


def test_sqlite_test_schema_matches_production_ddl(tmp_path):
    """Verify test fixtures utilizing SQLITE_TEST_SCHEMA create tables matching production DDL."""
    import importlib.util
    import re

    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    spec = importlib.util.spec_from_file_location("test_conftest", conftest_path)
    assert spec is not None and spec.loader is not None
    conftest_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest_mod)

    derived_schema = get_sqlite_schema()
    assert SQLITE_DEFAULT_SCHEMA.strip() == derived_schema.strip()
    test_schema = getattr(conftest_mod, "SQLITE_TEST_SCHEMA").strip()
    assert test_schema == derived_schema.strip()

    # Verify execution of SQLITE_TEST_SCHEMA yields all production tables
    engine = create_engine(f"sqlite:///{tmp_path / 'conftest_test.db'}")
    try:
        from shiro_mlops.core.database import _execute_sql_statements

        _execute_sql_statements(engine, test_schema.split(";"))
        inspector = inspect(engine)
        ddl = get_timescale_init_ddl()
        expected_tables = set(
            re.findall(
                r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_]+)",
                ddl,
                re.IGNORECASE,
            )
        )
        assert expected_tables.issubset(set(inspector.get_table_names()))
    finally:
        engine.dispose()


def test_new_table_in_ddl_automatically_propagates_to_sqlite(tmp_path):
    """Verify adding a new hypertable to DDL automatically produces valid SQLite schema."""
    custom_ddl = """
    CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

    CREATE TABLE IF NOT EXISTS raw_future_snapshot (
        observed_at TIMESTAMPTZ NOT NULL,
        feature_val DOUBLE PRECISION NOT NULL,
        meta JSONB NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (observed_at)
    );

    SELECT create_hypertable('raw_future_snapshot', 'observed_at');
    """
    stmts = convert_timescale_ddl_to_sqlite(custom_ddl)
    assert len(stmts) == 1

    engine = create_engine(f"sqlite:///{tmp_path / 'future.db'}")
    try:
        with engine.connect() as conn:
            for s in stmts:
                conn.execute(text(s))
            conn.commit()

        inspector = inspect(engine)
        assert "raw_future_snapshot" in inspector.get_table_names()
        pk = inspector.get_pk_constraint("raw_future_snapshot")
        assert pk["constrained_columns"] == ["observed_at"]
    finally:
        engine.dispose()
