"""The ingestion tables (擷取資料表): everything a rebuild empties and the import fills again.

A rebuild touches nothing else, so a table belongs here only if every row of it can be derived
from the raw responses alone.
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_import.ledger import LEDGER_TABLE
from shiro_mlops.raw_import.status import LAST_OUTCOME_TABLE, STATUS_TABLE

INGESTION_TABLES = (
    "raw_cwa_observation_batch",
    "raw_cwa_station_observation",
    "raw_cwa_forecast_release",
    "raw_cwa_township_forecast",
    "raw_taipower_supply_demand_snapshot",
    "raw_taipower_regional_supply_demand_snapshot",
    "raw_taipower_unit_generation_batch",
    "raw_taipower_unit_generation_snapshot",
    LEDGER_TABLE,
    STATUS_TABLE,
)

RAW_TABLES_A_REBUILD_KEEPS = frozenset({"raw_taipower_load", LAST_OUTCOME_TABLE})
"""``raw_*`` tables that are not ingested: the hourly actual load is derived here (ADR-0008), and
how the last import ended is about the import, not in any raw response."""


def holds_rows_of(conn: Connection, source_id: str) -> bool:
    """Whether any table the source is imported into holds a row of it."""
    declared = SOURCE_IMPORTS[source_id]
    of_source, params = "", {}
    if declared.dataset_id is not None:
        of_source, params = "WHERE dataset_id = :dataset_id", {"dataset_id": declared.dataset_id}
    return any(
        conn.execute(text(f"SELECT 1 FROM {table} {of_source} LIMIT 1"), params).first() is not None
        for table in declared.tables
    )


def clear_ingestion_tables(conn: Connection) -> None:
    """Empty every ingestion table in the caller's transaction."""
    if conn.dialect.name == "sqlite":
        for table in INGESTION_TABLES:
            conn.execute(text(f"DELETE FROM {table}"))
        return
    # WHY-NOT(INGESTION_TABLES): never truncated with CASCADE, which would also empty any
    # table that comes to reference one of these.
    tables = ", ".join(INGESTION_TABLES)
    conn.execute(text(f"TRUNCATE {tables}"))
