"""Ordered schema migrations, each recorded once in ``schema_migration`` (ADR-0017).

The baseline DDL (``src/shiro_mlops/core/sql/01_init_hypertables.sql``) is frozen: a
change to a table that already exists is a migration appended to ``MIGRATIONS``, never
an edit to that table's ``CREATE TABLE``. Fresh and existing databases take the same
path: the baseline runs, then every migration missing from the record is applied in
order.

A migration and its record row share one transaction, so a migration is either
unapplied or applied; a failure rolls both back, DDL included, and the next run retries.

On TimescaleDB the baseline and each migration run under one advisory lock
(``hold_schema_lock``), so processes that start together set up the schema one at a
time. The baseline runs at every startup, so it only creates what is missing; anything
that changes an existing table, even ``ADD COLUMN IF NOT EXISTS``, locks that table and
belongs here.

Migrations 0001 to 0004 predate the record. Each keeps the probe it used to decide
whether it had been applied, which is what lets a database older than the record be
recorded without redoing work. A migration added from 0005 on needs no probe.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.constants import NATIONWIDE_SUBJECT, SUBJECT_COL

logger = logging.getLogger(__name__)

SCHEMA_MIGRATION_TABLE = "schema_migration"

_LEGACY_NATIONWIDE_SUBJECT = "Taipei"
_LEGACY_CWA_HEADER_STATUS_COLUMN = "status"
# WHY-NOT(_CWA_HEADER_TABLES): 不引用 src/shiro_mlops/core/database.py 的表名常數。遷移記錄的是
# 當時的 schema，日後表改名不應改變已套用遷移的意義；該模組也匯入本模組，反向匯入會成環。
_CWA_HEADER_TABLES = ("raw_cwa_observation_batch", "raw_cwa_forecast_release")

# WHY-NOT(_MIGRATION_LOCK_KEY): 固定值而非每個遷移各一把鎖。基線與每筆遷移都搶同一把鎖，
# 後到者才會等前者提交後才建表或重查紀錄；值本身無意義，只需不與其他 advisory lock 使用者相撞。
_MIGRATION_LOCK_KEY = 2960_0017


@dataclass(frozen=True)
class SchemaMigration:
    """One schema change, applied at most once per database.

    ``id`` is the persisted record key: a four-digit sequence number plus a name. It
    must never change once shipped. ``apply`` receives the connection whose transaction
    also writes the record row, and must not commit or open a transaction of its own.
    """

    id: str
    apply: Callable[[Connection], None]


class UnknownSchemaMigrationError(RuntimeError):
    """The database records a migration this program version does not know.

    It was migrated by a newer program version. Downgrades are not supported, so
    schema setup refuses to continue rather than run against an unknown schema.
    """


def _isolate_legacy_cwa_weather(connection: Connection) -> None:
    """Move ambiguous pre-canonical weather rows into the permanent legacy table."""
    tables = set(inspect(connection).get_table_names())
    if "raw_cwa_weather" not in tables:
        return

    if "legacy_cwa_weather" not in tables:
        connection.execute(text("ALTER TABLE raw_cwa_weather RENAME TO legacy_cwa_weather"))
        return

    insert_statement = (
        """
        INSERT OR IGNORE INTO legacy_cwa_weather
            (time, location, temperature, relative_humidity, created_at)
        SELECT time, location, temperature, relative_humidity, created_at
        FROM raw_cwa_weather
        """
        if connection.dialect.name == "sqlite"
        else """
        INSERT INTO legacy_cwa_weather
            (time, location, temperature, relative_humidity, created_at)
        SELECT time, location, temperature, relative_humidity, created_at
        FROM raw_cwa_weather
        ON CONFLICT (time, location) DO NOTHING
        """
    )
    connection.execute(text(insert_statement))
    connection.execute(text("DROP TABLE raw_cwa_weather"))


def _taipower_load_columns(connection: Connection) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns("raw_taipower_load")}


def _add_taipower_load_source_column(connection: Connection) -> None:
    """Add the derivation provenance column to load tables created before ADR-0008.

    The column stays nullable on upgraded databases: NULL identifies d015046-era
    rows so operators can review and remove them before NOT NULL is enforced
    (docs/how-to/remove-legacy-d015046-load-rows.md). Existing rows are never
    rewritten here because relabelling them would mix incompatible load semantics.
    """
    if "source" in _taipower_load_columns(connection):
        return
    connection.execute(text("ALTER TABLE raw_taipower_load ADD COLUMN source VARCHAR(32)"))
    logger.warning(
        "Added nullable raw_taipower_load.source; rows with NULL source predate the "
        "regional snapshot derivation and must be removed by an operator."
    )


def _migrate_taipower_load_subject(connection: Connection) -> None:
    """Identify load series by prediction subject instead of a place name (ADR-0009).

    Before ADR-0009 nationwide load was stored under the weather reference point's
    name, ``Taipei``. Rename and relabel share the migration's transaction, so an
    interrupted upgrade never leaves a renamed column still holding the legacy value.
    """
    if SUBJECT_COL not in _taipower_load_columns(connection):
        connection.execute(
            text(f"ALTER TABLE raw_taipower_load RENAME COLUMN location TO {SUBJECT_COL}")
        )
    relabelled = connection.execute(
        text(
            f"UPDATE raw_taipower_load SET {SUBJECT_COL} = :subject WHERE {SUBJECT_COL} = :legacy"
        ),
        {"subject": NATIONWIDE_SUBJECT, "legacy": _LEGACY_NATIONWIDE_SUBJECT},
    ).rowcount
    if relabelled:
        logger.warning(
            "Relabelled %s raw_taipower_load rows from subject %r to %r.",
            relabelled,
            _LEGACY_NATIONWIDE_SUBJECT,
            NATIONWIDE_SUBJECT,
        )


def _drop_cwa_header_status_columns(connection: Connection) -> None:
    """Drop the stored ``status`` column from CWA batch and release headers (#291).

    The missing list is the only record of CWA ingestion completeness; a stored status
    could contradict it. Neither header table is a hypertable, so a plain ``DROP COLUMN``
    works on SQLite and PostgreSQL alike. Tables already without the column are skipped.
    On PostgreSQL the drop is ``IF EXISTS``: a process still running a program version
    older than the migration record drops the column without taking the migration lock,
    so the column may vanish between inspection and drop. SQLite has no
    ``DROP COLUMN IF EXISTS``.
    """
    if_exists = "" if connection.dialect.name == "sqlite" else "IF EXISTS "
    inspector = inspect(connection)
    for table in _CWA_HEADER_TABLES:
        columns = {column["name"] for column in inspector.get_columns(table)}
        if _LEGACY_CWA_HEADER_STATUS_COLUMN not in columns:
            continue
        connection.execute(
            text(f"ALTER TABLE {table} DROP COLUMN {if_exists}{_LEGACY_CWA_HEADER_STATUS_COLUMN}")
        )
        logger.warning(
            "Dropped %s.%s; CWA ingestion completeness now derives from the missing list.",
            table,
            _LEGACY_CWA_HEADER_STATUS_COLUMN,
        )


def _add_cwa_township_forecast_location_name(connection: Connection) -> None:
    """Add the township name column to forecast tables created before it existed (#374).

    This was an ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` in the baseline, which every
    startup ran: PostgreSQL takes ACCESS EXCLUSIVE before it checks for the column, so each
    Dagster step and API start waited behind every reader of the hypertable. The baseline's
    ``CREATE TABLE`` already has the column, so on a fresh database this changes nothing.
    SQLite is skipped: its databases come from that ``CREATE TABLE`` in tests, the baseline
    statement never ran there, and SQLite has no ``ADD COLUMN IF NOT EXISTS``.
    """
    if connection.dialect.name == "sqlite":
        return
    connection.execute(
        text(
            "ALTER TABLE raw_cwa_township_forecast "
            "ADD COLUMN IF NOT EXISTS location_name VARCHAR(128)"
        )
    )


def _move_unit_generation_payload_to_batch(connection: Connection) -> None:
    """Keep each unit-generation response once per slot instead of on every unit row (#372).

    Every unit row of a slot was written with the same response, except after a rerun whose
    response lacked a unit: that unit's row kept the earlier response and its earlier
    ``source_time``. The header therefore takes the payload of a row with the latest
    ``source_time``, ties broken by ``(unit_type, unit_name)``.
    Dropping the column frees no disk space by itself: PostgreSQL keeps the dropped values
    until the rows are rewritten, for example by ``VACUUM FULL`` on each chunk.
    """
    connection.execute(
        text(
            """
            INSERT INTO raw_taipower_unit_generation_batch (observed_at, raw_payload)
            SELECT observed_at, raw_payload
            FROM (
                SELECT
                    observed_at,
                    raw_payload,
                    ROW_NUMBER() OVER (
                        PARTITION BY observed_at
                        ORDER BY source_time DESC, unit_type, unit_name
                    ) AS unit_rank
                FROM raw_taipower_unit_generation_snapshot
            ) AS ranked
            WHERE unit_rank = 1
            """
        )
    )
    connection.execute(
        text("ALTER TABLE raw_taipower_unit_generation_snapshot DROP COLUMN raw_payload")
    )


def _create_worktree_update(connection: Connection) -> None:
    """Create the append-only log of host update command runs (ADR-0020 §2.8).

    A migration rather than a baseline table: the append-only triggers differ between
    TimescaleDB and SQLite, and the baseline reaches SQLite only as its ``CREATE TABLE``
    statements. Not a hypertable: one row per manual run, read newest first.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE worktree_update (
                {id_column},
                updated_at {time_type} NOT NULL,
                from_commit VARCHAR(64) NOT NULL,
                to_commit VARCHAR(64) NOT NULL,
                target_commit VARCHAR(64),
                method VARCHAR(16),
                outcome VARCHAR(32) NOT NULL,
                forced BOOLEAN NOT NULL,
                detail TEXT NOT NULL
            )
            """
        )
    )
    _reject_row_changes(connection, "worktree_update")


def _create_activation(connection: Connection) -> None:
    """Create the append-only log of serving model changes (ADR-0020 §2.4).

    One row each time a task's serving model changes. ``basis_record_id`` names the row
    the basis refers to: a ``gate`` verdict or, for a ``rollback``, the earlier
    activation; ``grandfathered`` refers to none. The value sets are checked here, not
    only in Python, because the reconciler and the API read rows other processes wrote.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE activation (
                {id_column},
                task_id VARCHAR(128) NOT NULL,
                model_sha256 CHAR(64) NOT NULL,
                provenance VARCHAR(16) NOT NULL
                    CHECK (provenance IN ('platform', 'handoff')),
                basis VARCHAR(16) NOT NULL
                    CHECK (basis IN ('gate', 'rollback', 'grandfathered')),
                basis_record_id BIGINT,
                platform_commit VARCHAR(64),
                activated_at {time_type} NOT NULL,
                CHECK ((basis = 'grandfathered') = (basis_record_id IS NULL))
            )
            """
        )
    )
    connection.execute(text("CREATE INDEX activation_task_id_idx ON activation (task_id, id)"))
    _reject_row_changes(connection, "activation")


def _create_servability_report(connection: Connection) -> None:
    """Create the append-only log of servability checks the platform ran (ADR-0020 §2.4).

    One row per check of one artifact; ``violations`` holds the report's rule codes,
    paths and messages as JSON text. Every report is kept.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE servability_report (
                {id_column},
                task_id VARCHAR(128) NOT NULL,
                model_sha256 CHAR(64) NOT NULL,
                provenance VARCHAR(16) NOT NULL
                    CHECK (provenance IN ('platform', 'handoff')),
                servable BOOLEAN NOT NULL,
                stage VARCHAR(16) NOT NULL,
                violations TEXT NOT NULL,
                platform_commit VARCHAR(64),
                checked_at {time_type} NOT NULL
            )
            """
        )
    )
    connection.execute(
        text(
            "CREATE INDEX servability_report_model_idx "
            "ON servability_report (task_id, model_sha256, id)"
        )
    )
    _reject_row_changes(connection, "servability_report")


def _create_gate_verdict(connection: Connection) -> None:
    """Create the append-only log of evaluation gate verdicts (ADR-0020 §2.3).

    One row per evaluation of a candidate against an opponent, keyed by both SHA-256s
    and the scorer version; ``opponent_sha256`` is NULL when the opponent was the
    output contract's naive baseline. ``report`` holds the evaluation's details as JSON
    text. Every verdict is kept.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE gate_verdict (
                {id_column},
                task_id VARCHAR(128) NOT NULL,
                candidate_sha256 CHAR(64) NOT NULL,
                candidate_provenance VARCHAR(16) NOT NULL
                    CHECK (candidate_provenance IN ('platform', 'handoff')),
                opponent_sha256 CHAR(64),
                verdict VARCHAR(16) NOT NULL
                    CHECK (verdict IN ('passed', 'failed', 'inconclusive')),
                scorer_version INTEGER NOT NULL,
                core_metric VARCHAR(64) NOT NULL,
                tolerance DOUBLE PRECISION,
                candidate_core_metric DOUBLE PRECISION,
                opponent_core_metric DOUBLE PRECISION,
                naive_core_metric DOUBLE PRECISION,
                window_start {time_type},
                window_end {time_type},
                report TEXT NOT NULL,
                evaluated_at {time_type} NOT NULL
            )
            """
        )
    )
    connection.execute(
        text(
            "CREATE INDEX gate_verdict_candidate_idx "
            "ON gate_verdict (task_id, candidate_sha256, id)"
        )
    )
    _reject_row_changes(connection, "gate_verdict")


def _create_model_load(connection: Connection) -> None:
    """Create the append-only log of the API's model load attempts (ADR-0020 §5, 2026-11-30 note).

    One row per attempt to load the model an activation names, loaded or failed;
    ``reason`` says why a failed attempt failed and is NULL exactly when it loaded.
    A failure repeated with the same reason is not written again.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE model_load (
                {id_column},
                task_id VARCHAR(128) NOT NULL,
                model_sha256 CHAR(64) NOT NULL,
                activation_id BIGINT NOT NULL,
                outcome VARCHAR(16) NOT NULL CHECK (outcome IN ('loaded', 'failed')),
                reason TEXT,
                attempted_at {time_type} NOT NULL,
                CHECK ((outcome = 'loaded') = (reason IS NULL))
            )
            """
        )
    )
    connection.execute(text("CREATE INDEX model_load_task_id_idx ON model_load (task_id, id)"))
    _reject_row_changes(connection, "model_load")


def _create_model_handoff(connection: Connection) -> None:
    """Create the append-only log of hand-off submissions (ADR-0020 §2.1, §2.4).

    One row per ``submit`` of a hand-off package: the SHA-256 of the copy in the
    hand-off store, the declared source revision and data freeze, and whether the
    source revision was an ancestor of the development branch at submission. Every
    submission is kept.
    """
    id_column, time_type = _record_columns(connection)
    connection.execute(
        text(
            f"""
            CREATE TABLE model_handoff (
                {id_column},
                task_id VARCHAR(128) NOT NULL,
                model_sha256 CHAR(64) NOT NULL,
                source_revision VARCHAR(64) NOT NULL,
                freeze_sha256 CHAR(64) NOT NULL,
                source_revision_on_dev BOOLEAN NOT NULL,
                submitted_at {time_type} NOT NULL
            )
            """
        )
    )
    connection.execute(
        text("CREATE INDEX model_handoff_model_idx ON model_handoff (model_sha256, id)")
    )
    _reject_row_changes(connection, "model_handoff")


_ROW_FETCH_TIME_COLUMNS = {
    "raw_cwa_station_observation": (
        "fetched_at",
        "temperature_c_fetched_at",
        "relative_humidity_pct_fetched_at",
    ),
    "raw_cwa_township_forecast": ("fetched_at",),
    "raw_taipower_supply_demand_snapshot": ("fetched_at",),
    "raw_taipower_regional_supply_demand_snapshot": ("fetched_at",),
    "raw_taipower_unit_generation_batch": ("fetched_at",),
    "raw_taipower_unit_generation_snapshot": ("fetched_at",),
}


def _add_row_fetch_times(connection: Connection) -> None:
    """Record on each ingested row when the response its values came from was fetched (ADR-0021).

    The two CWA headers already hold a ``fetched_at``. The columns stay NULL on the rows
    stored before them: nobody recorded those fetch times, and a NULL one counts as fetched
    before any other. A nullable column without a default changes only the catalog, so the
    hypertables' chunks are not rewritten.
    """
    _, time_type = _record_columns(connection)
    for table, columns in _ROW_FETCH_TIME_COLUMNS.items():
        for column in columns:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {time_type}"))


_WHOLE_RESPONSE_TABLES = (
    "raw_cwa_observation_batch",
    "raw_cwa_forecast_release",
    "raw_taipower_supply_demand_snapshot",
    "raw_taipower_unit_generation_batch",
)


def _allow_null_whole_responses(connection: Connection) -> None:
    """Let the four tables that held whole responses leave ``raw_payload`` NULL (ADR-0021).

    An imported row's response is the object it came from, so the import stores none; rows the
    host's own ingestion writes keep theirs. SQLite cannot drop a column constraint, so there
    each table is rebuilt with its rows.
    """
    for table in _WHOLE_RESPONSE_TABLES:
        if connection.dialect.name == "sqlite":
            _rebuild_with_nullable_raw_payload(connection, table)
        else:
            connection.execute(text(f"ALTER TABLE {table} ALTER COLUMN raw_payload DROP NOT NULL"))


def _rebuild_with_nullable_raw_payload(connection: Connection, table: str) -> None:
    create = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
        {"name": table},
    ).scalar_one()
    relaxed, replaced = re.subn(
        r"(\braw_payload\s+\w+)\s+NOT\s+NULL", r"\1", create, flags=re.IGNORECASE
    )
    if replaced != 1:
        raise RuntimeError(f"Cannot relax NOT NULL on {table}.raw_payload: {create}")
    columns = ", ".join(column["name"] for column in inspect(connection).get_columns(table))
    before = f"{table}_before_nullable_payload"
    connection.execute(text(f"ALTER TABLE {table} RENAME TO {before}"))
    connection.execute(text(relaxed))
    connection.execute(text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {before}"))
    connection.execute(text(f"DROP TABLE {before}"))


def _add_issued_forecast_import_state(connection: Connection) -> None:
    """Record the import state and watermark of every source as of each issue (ADR-0021 §2.5).

    JSON text, null on the forecasts issued before this column and where importing is off.
    """
    connection.execute(text("ALTER TABLE issued_forecast ADD COLUMN import_state TEXT"))


# WHY-NOT(_ISSUED_FORECAST_TASK_BEFORE_PER_TASK): 遷移記錄的是當時唯一會發布的 ML 任務。
# 日後識別字串若改名，已回填的列仍應保持這次寫入的值。
_ISSUED_FORECAST_TASK_BEFORE_PER_TASK = "dynamic_horizon_forecast"


def _add_issued_forecast_task_id(connection: Connection) -> None:
    """Record which ML task issued each forecast, and key both tables by that task (ADR-0022 §2.2).

    Every row stored before this migration belongs to the dynamic horizon forecast, the only
    task that issued. SQLite cannot add a column to a primary key, so there each table is
    rebuilt with its rows. On TimescaleDB ``issued_forecast_step`` is a hypertable partitioned
    by ``issued_at``; the new primary key still includes that column.
    """
    if connection.dialect.name == "sqlite":
        _rebuild_issued_forecast_with_task_id(connection)
        _rebuild_issued_forecast_step_with_task_id(connection)
        return
    _add_task_id_and_rekey(
        connection,
        "issued_forecast",
        "issued_forecast_pkey",
        "task_id, issued_at",
    )
    _add_task_id_and_rekey(
        connection,
        "issued_forecast_step",
        "issued_forecast_step_pkey",
        "task_id, issued_at, target_hour",
    )


def _add_task_id_and_rekey(
    connection: Connection, table: str, primary_key: str, columns: str
) -> None:
    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN task_id VARCHAR(128)"))
    connection.execute(
        text(f"UPDATE {table} SET task_id = :task_id"),
        {"task_id": _ISSUED_FORECAST_TASK_BEFORE_PER_TASK},
    )
    connection.execute(text(f"ALTER TABLE {table} ALTER COLUMN task_id SET NOT NULL"))
    connection.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT {primary_key}"))
    connection.execute(text(f"ALTER TABLE {table} ADD PRIMARY KEY ({columns})"))


def _rebuild_issued_forecast_with_task_id(connection: Connection) -> None:
    connection.execute(text("ALTER TABLE issued_forecast RENAME TO issued_forecast_before_task_id"))
    connection.execute(
        text(
            """
            CREATE TABLE issued_forecast (
                task_id VARCHAR(128) NOT NULL,
                issued_at TIMESTAMP NOT NULL,
                load_anchor TIMESTAMP NOT NULL,
                status VARCHAR(16) NOT NULL,
                model_sha256 VARCHAR(64) NOT NULL,
                mlflow_model_version VARCHAR(64),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                import_state TEXT,
                PRIMARY KEY (task_id, issued_at)
            )
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO issued_forecast (
                task_id, issued_at, load_anchor, status, model_sha256,
                mlflow_model_version, created_at, import_state
            )
            SELECT
                :task_id, issued_at, load_anchor, status, model_sha256,
                mlflow_model_version, created_at, import_state
            FROM issued_forecast_before_task_id
            """
        ),
        {"task_id": _ISSUED_FORECAST_TASK_BEFORE_PER_TASK},
    )
    connection.execute(text("DROP TABLE issued_forecast_before_task_id"))


def _rebuild_issued_forecast_step_with_task_id(connection: Connection) -> None:
    connection.execute(
        text("ALTER TABLE issued_forecast_step RENAME TO issued_forecast_step_before_task_id")
    )
    connection.execute(
        text(
            """
            CREATE TABLE issued_forecast_step (
                task_id VARCHAR(128) NOT NULL,
                issued_at TIMESTAMP NOT NULL,
                target_hour TIMESTAMP NOT NULL,
                predicted_load_mw DOUBLE PRECISION NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (task_id, issued_at, target_hour)
            )
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO issued_forecast_step (
                task_id, issued_at, target_hour, predicted_load_mw, created_at
            )
            SELECT
                :task_id, issued_at, target_hour, predicted_load_mw, created_at
            FROM issued_forecast_step_before_task_id
            """
        ),
        {"task_id": _ISSUED_FORECAST_TASK_BEFORE_PER_TASK},
    )
    connection.execute(text("DROP TABLE issued_forecast_step_before_task_id"))


def _record_columns(connection: Connection) -> tuple[str, str]:
    """The id column and timestamp type of a platform record table on this dialect."""
    if connection.dialect.name == "sqlite":
        return "id INTEGER NOT NULL PRIMARY KEY", "TIMESTAMP"
    return "id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY", "TIMESTAMPTZ"


def _reject_row_changes(connection: Connection, table: str) -> None:
    """Make ``table`` append-only: the database itself rejects UPDATE, DELETE and TRUNCATE."""
    message = f"{table} is append-only"
    if connection.dialect.name == "sqlite":
        for event in ("UPDATE", "DELETE"):
            connection.execute(
                text(
                    f"CREATE TRIGGER {table}_reject_{event.lower()} BEFORE {event} ON {table} "
                    f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
                )
            )
        return
    connection.execute(
        text(
            "CREATE OR REPLACE FUNCTION reject_append_only_change() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN "
            "RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; "
            "END $$"
        )
    )
    connection.execute(
        text(
            f"CREATE TRIGGER {table}_append_only "
            f"BEFORE UPDATE OR DELETE OR TRUNCATE ON {table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION reject_append_only_change()"
        )
    )


MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration("0001_isolate_legacy_cwa_weather", _isolate_legacy_cwa_weather),
    SchemaMigration("0002_add_taipower_load_source_column", _add_taipower_load_source_column),
    SchemaMigration("0003_migrate_taipower_load_subject", _migrate_taipower_load_subject),
    SchemaMigration("0004_drop_cwa_header_status_columns", _drop_cwa_header_status_columns),
    SchemaMigration(
        "0005_add_cwa_township_forecast_location_name", _add_cwa_township_forecast_location_name
    ),
    SchemaMigration(
        "0006_move_unit_generation_payload_to_batch", _move_unit_generation_payload_to_batch
    ),
    SchemaMigration("0007_create_worktree_update", _create_worktree_update),
    SchemaMigration("0008_create_activation", _create_activation),
    SchemaMigration("0009_create_servability_report", _create_servability_report),
    SchemaMigration("0010_create_gate_verdict", _create_gate_verdict),
    SchemaMigration("0011_create_model_load", _create_model_load),
    SchemaMigration("0012_create_model_handoff", _create_model_handoff),
    SchemaMigration("0013_add_row_fetch_times", _add_row_fetch_times),
    SchemaMigration("0014_allow_null_whole_responses", _allow_null_whole_responses),
    SchemaMigration("0015_add_issued_forecast_import_state", _add_issued_forecast_import_state),
    SchemaMigration("0016_add_issued_forecast_task_id", _add_issued_forecast_task_id),
)


def hold_schema_lock(connection: Connection) -> None:
    """Serialize schema setup across processes until this connection's transaction ends.

    The API and each Dagster run set up the schema on their own, often at the same moment.
    Without the lock two of them can both find a table missing and both create it, and the
    later one fails. SQLite is used only by tests and takes no lock.

    Parameters
    ----------
    connection : Connection
        Connection inside the transaction that runs the schema change.
    """
    if connection.dialect.name != "sqlite":
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK_KEY})


def apply_schema_migrations(
    engine: Engine, migrations: tuple[SchemaMigration, ...] = MIGRATIONS
) -> None:
    """Apply, in order, every migration the database has not recorded yet.

    The baseline DDL must already have run, since it creates the record table. When
    every migration is recorded this costs one query and takes no lock.

    Parameters
    ----------
    engine : Engine
        Engine of the database to migrate.
    migrations : tuple[SchemaMigration, ...]
        The ordered migrations this program version knows. Only tests pass their own.

    Raises
    ------
    UnknownSchemaMigrationError
        If the record holds an id that is not in ``migrations``.
    """
    with engine.connect() as connection:
        recorded = set(
            connection.execute(text(f"SELECT id FROM {SCHEMA_MIGRATION_TABLE}")).scalars()
        )
    unknown = sorted(recorded - {migration.id for migration in migrations})
    if unknown:
        raise UnknownSchemaMigrationError(
            f"{SCHEMA_MIGRATION_TABLE} records migrations unknown to this program version: "
            f"{', '.join(unknown)}. The database was migrated by a newer version; "
            "downgrades are not supported."
        )
    for migration in migrations:
        if migration.id not in recorded:
            _apply_unless_recorded(engine, migration)


def _apply_unless_recorded(engine: Engine, migration: SchemaMigration) -> None:
    """Run one migration and write its record row in a single transaction.

    On TimescaleDB the transaction first takes an advisory lock, then re-reads the
    record: the API and each Dagster run set up the schema on their own, and a process
    that waited for the lock must see that the holder already applied the migration.
    """
    with engine.begin() as connection:
        _begin_on_sqlite(connection)
        hold_schema_lock(connection)
        already_recorded = connection.execute(
            text(f"SELECT 1 FROM {SCHEMA_MIGRATION_TABLE} WHERE id = :id"), {"id": migration.id}
        ).first()
        if already_recorded:
            return
        migration.apply(connection)
        connection.execute(
            text(f"INSERT INTO {SCHEMA_MIGRATION_TABLE} (id) VALUES (:id)"), {"id": migration.id}
        )
        logger.info("Applied schema migration %s.", migration.id)


# WHY-NOT(_begin_on_sqlite): engine.begin() alone opens no transaction on SQLite. The sqlite3 driver
# begins one only before INSERT, UPDATE or DELETE, so DDL ahead of them would commit on its own and
# a migration failing midway would leave half-rebuilt tables that make the retry fail.
def _begin_on_sqlite(connection: Connection) -> None:
    if connection.dialect.name == "sqlite":
        connection.execute(text("BEGIN"))
