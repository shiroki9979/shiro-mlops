"""Repository managing persistence and queries for Taipower unit net-generation batches."""

import logging
from datetime import datetime

from sqlalchemy import RowMapping, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.data.fetched_table import FetchedTable
from shiro_mlops.data.repository_utils import (
    deserialize_raw_payload,
    serialize_optional_raw_payload,
)
from shiro_mlops.data.taipower_unit_generation import (
    TaipowerUnitGenerationBatch,
    TaipowerUnitGenerationSnapshot,
)

logger = logging.getLogger(__name__)

_BATCH_TABLE = "raw_taipower_unit_generation_batch"
_SNAPSHOT_TABLE = "raw_taipower_unit_generation_snapshot"
_BATCH = FetchedTable(name=_BATCH_TABLE, key=("observed_at",), values=("raw_payload",))
_SNAPSHOT = FetchedTable(
    name=_SNAPSHOT_TABLE,
    key=("observed_at", "unit_type", "unit_name"),
    values=(
        "source_time",
        "capacity_mw",
        "net_generation_mw",
        "capacity_ratio_pct",
        "remark",
    ),
)


class TaipowerUnitGenerationRepository:
    """Repository dedicated to Taipower generator unit net-generation batches.

    A batch is one header row holding the source response and one row per unit snapshot.
    """

    def __init__(
        self,
        engine: Engine | None = None,
        auto_init: bool = True,
    ) -> None:
        """Initialize repository with SQLAlchemy engine.

        Parameters
        ----------
        engine : Engine | None
            Optional pre-configured SQLAlchemy Engine. Defaults to timescale engine.
        auto_init : bool
            Whether to ensure tables and hypertables exist on initialization. Defaults to True.
        """
        self.engine = engine if engine is not None else get_timescale_engine()
        if auto_init:
            ensure_timescale_hypertables(self.engine)

    def upsert(self, batch: TaipowerUnitGenerationBatch, *, fetched_at: datetime) -> int:
        """Upsert a batch's header and unit snapshots in one transaction.

        The header is keyed by ``observed_at`` and each snapshot by observed_at and unit
        identity. ``fetched_at`` is when the response was received, in Taiwan-local time: the
        slot's header holds the response fetched last, and each unit the last one that had it.

        Returns
        -------
        int
            Number of unit snapshots written.
        """
        with self.engine.begin() as conn:
            self.upsert_in(conn, batch, fetched_at=fetched_at)
        logger.info(
            "Upserted %s unit-generation snapshots for observed_at=%s",
            len(batch.snapshots),
            batch.observed_at.isoformat(),
        )
        return len(batch.snapshots)

    @staticmethod
    def upsert_in(
        conn: Connection, batch: TaipowerUnitGenerationBatch, *, fetched_at: datetime
    ) -> None:
        """``upsert`` inside the caller's transaction."""
        header = {
            "observed_at": to_storage_time(batch.observed_at),
            "raw_payload": serialize_optional_raw_payload(batch.raw_payload),
        }
        records = [
            {
                "observed_at": to_storage_time(snapshot.observed_at),
                "unit_type": snapshot.unit_type,
                "unit_name": snapshot.unit_name,
                "source_time": to_storage_time(snapshot.source_time),
                "capacity_mw": snapshot.capacity_mw,
                "net_generation_mw": snapshot.net_generation_mw,
                "capacity_ratio_pct": snapshot.capacity_ratio_pct,
                "remark": snapshot.remark,
            }
            for snapshot in batch.snapshots
        ]
        _BATCH.upsert(conn, [header], fetched_at=fetched_at)
        _SNAPSHOT.upsert(conn, records, fetched_at=fetched_at)

    def fetch(self, observed_at: datetime) -> TaipowerUnitGenerationBatch | None:
        """Fetch the batch of a Taiwan-local observation slot, or ``None`` if none was written.

        Snapshots are sorted by unit identity. Both instants are NOT NULL in the schema; a
        NULL one means corrupted storage and raises instead of being filled from the query
        slot. A header without unit rows is corrupted storage too and raises ``ValueError``.
        """
        params = {"observed_at": to_storage_time(observed_at)}
        header_query = text(
            f"SELECT observed_at, raw_payload FROM {_BATCH_TABLE} WHERE observed_at = :observed_at"
        )
        snapshot_query = text(
            f"""
            SELECT
                observed_at,
                unit_type,
                unit_name,
                source_time,
                capacity_mw,
                net_generation_mw,
                capacity_ratio_pct,
                remark
            FROM {_SNAPSHOT_TABLE}
            WHERE observed_at = :observed_at
            """
        )

        with self.engine.connect() as conn:
            header = conn.execute(header_query, params).mappings().first()
            if header is None:
                return None
            rows = conn.execute(snapshot_query, params).mappings().all()

        return TaipowerUnitGenerationBatch(
            observed_at=from_storage_time(
                header["observed_at"], column=f"{_BATCH_TABLE}.observed_at"
            ),
            raw_payload=deserialize_raw_payload(header["raw_payload"]),
            snapshots=tuple(
                sorted(
                    (_snapshot_from_row(row) for row in rows),
                    key=lambda snapshot: (snapshot.unit_type, snapshot.unit_name),
                )
            ),
        )


def _snapshot_from_row(row: RowMapping) -> TaipowerUnitGenerationSnapshot:
    return TaipowerUnitGenerationSnapshot(
        observed_at=from_storage_time(row["observed_at"], column=f"{_SNAPSHOT_TABLE}.observed_at"),
        unit_type=str(row["unit_type"]),
        unit_name=str(row["unit_name"]),
        source_time=from_storage_time(row["source_time"], column=f"{_SNAPSHOT_TABLE}.source_time"),
        capacity_mw=None if row["capacity_mw"] is None else float(row["capacity_mw"]),
        net_generation_mw=(
            None if row["net_generation_mw"] is None else float(row["net_generation_mw"])
        ),
        capacity_ratio_pct=(
            None if row["capacity_ratio_pct"] is None else float(row["capacity_ratio_pct"])
        ),
        remark=row["remark"],
    )
