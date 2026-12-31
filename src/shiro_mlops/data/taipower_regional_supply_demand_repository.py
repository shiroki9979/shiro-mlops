"""Repository managing persistence and queries for Taipower regional supply-demand snapshots."""

import logging
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.storage_time import from_storage_time, half_open_window, to_storage_time
from shiro_mlops.data.fetched_table import FetchedTable
from shiro_mlops.data.repository_utils import deserialize_raw_payload, serialize_raw_payload
from shiro_mlops.data.taipower_regional_supply_demand import (
    REGIONAL_SUPPLY_DEMAND_REGIONS,
    KnownRegionalSupplyDemandSnapshot,
    TaipowerRegionalSupplyDemandSnapshot,
)

logger = logging.getLogger(__name__)

_TABLE = "raw_taipower_regional_supply_demand_snapshot"
_SNAPSHOT = FetchedTable(
    name=_TABLE,
    key=("observed_at", "region"),
    values=("source_time", "generation_wan_kw", "load_wan_kw", "raw_payload"),
)


class TaipowerRegionalSupplyDemandRepository:
    """Repository dedicated to Taipower regional supply-demand snapshots."""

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

    def upsert(
        self, snapshots: list[TaipowerRegionalSupplyDemandSnapshot], *, fetched_at: datetime
    ) -> int:
        """Upsert one response's regional snapshots keyed by (observed_at, region).

        ``fetched_at`` is when the response was received, in Taiwan-local time; a region of the
        same slot fetched later, or missing from this response, stays.
        """
        if not snapshots:
            return 0

        with self.engine.begin() as conn:
            self.upsert_in(conn, snapshots, fetched_at=fetched_at)

        logger.info(
            "Upserted %s regional supply-demand snapshots for observed_at=%s",
            len(snapshots),
            snapshots[0].observed_at.isoformat(),
        )
        return len(snapshots)

    @staticmethod
    def upsert_in(
        conn: Connection,
        snapshots: Sequence[TaipowerRegionalSupplyDemandSnapshot],
        *,
        fetched_at: datetime,
    ) -> None:
        """``upsert`` inside the caller's transaction."""
        records = [
            {
                "observed_at": to_storage_time(snapshot.observed_at),
                "region": snapshot.region,
                "source_time": to_storage_time(snapshot.source_time),
                "generation_wan_kw": snapshot.generation_wan_kw,
                "load_wan_kw": float(snapshot.load_wan_kw),
                "raw_payload": serialize_raw_payload(snapshot.raw_payload),
            }
            for snapshot in snapshots
        ]
        _SNAPSHOT.upsert(conn, records, fetched_at=fetched_at)

    def fetch(self, observed_at: datetime) -> list[TaipowerRegionalSupplyDemandSnapshot]:
        """Fetch regional snapshots for a Taiwan-local observation slot."""
        query = text(
            f"""
            {_SELECT_SNAPSHOT_COLUMNS}
            WHERE observed_at = :observed_at
            """
        )
        params = {"observed_at": to_storage_time(observed_at)}

        with self.engine.connect() as conn:
            rows = conn.execute(query, params).mappings().all()

        # 以北中南東固定順序回傳，避免字碼排序打亂領域慣用順序。
        region_order = {
            region: index for index, region in enumerate(REGIONAL_SUPPLY_DEMAND_REGIONS)
        }
        snapshots = [_row_to_snapshot(row) for row in rows]
        unknown_rank = len(REGIONAL_SUPPLY_DEMAND_REGIONS)
        snapshots.sort(key=lambda item: region_order.get(item.region, unknown_rank))
        return snapshots

    def fetch_by_source_time(
        self, start_time: datetime, end_time: datetime
    ) -> list[KnownRegionalSupplyDemandSnapshot]:
        """Fetch snapshots whose Taiwan-local source_time is in [start_time, end_time).

        Each carries the instant it became known, stored as ``created_at``.
        """
        window = half_open_window("source_time", start_time, end_time)
        query = text(
            f"""
            {_SELECT_SNAPSHOT_COLUMNS}
            WHERE {window.sql}
            ORDER BY source_time ASC, observed_at ASC, region ASC
            """
        )

        with self.engine.connect() as conn:
            rows = conn.execute(query, window.params).mappings().all()
        return [
            KnownRegionalSupplyDemandSnapshot(
                **vars(_row_to_snapshot(row)), known_at=_required_instant(row, "created_at")
            )
            for row in rows
        ]

    def source_times(self, slots: Collection[datetime]) -> set[datetime]:
        """The Taiwan-local source times stored in the given observation slots."""
        if not slots:
            return set()
        query = text(
            """
            SELECT DISTINCT observed_at, source_time
            FROM raw_taipower_regional_supply_demand_snapshot
            WHERE observed_at BETWEEN :first AND :last
            """
        )
        bounds = {"first": to_storage_time(min(slots)), "last": to_storage_time(max(slots))}
        with self.engine.connect() as conn:
            rows = conn.execute(query, bounds).all()
        return {
            from_storage_time(row.source_time, column=f"{_TABLE}.source_time")
            for row in rows
            if from_storage_time(row.observed_at, column=f"{_TABLE}.observed_at") in slots
        }


_SELECT_SNAPSHOT_COLUMNS = """
    SELECT
        observed_at,
        region,
        source_time,
        generation_wan_kw,
        load_wan_kw,
        raw_payload,
        created_at
    FROM raw_taipower_regional_supply_demand_snapshot
"""


def _row_to_snapshot(row: Any) -> TaipowerRegionalSupplyDemandSnapshot:
    """Map a database row back to a Taiwan-local typed snapshot.

    Both timestamps are NOT NULL in the schema; a missing one means corrupted
    storage, and substituting a query bound would silently mislabel the sample.
    """
    return TaipowerRegionalSupplyDemandSnapshot(
        observed_at=_required_instant(row, "observed_at"),
        region=str(row["region"]),
        source_time=_required_instant(row, "source_time"),
        generation_wan_kw=(
            None if row["generation_wan_kw"] is None else float(row["generation_wan_kw"])
        ),
        load_wan_kw=float(row["load_wan_kw"]),
        raw_payload=deserialize_raw_payload(row["raw_payload"]),
    )


def _required_instant(row: Any, column: str) -> datetime:
    return from_storage_time(row[column], column=f"{_TABLE}.{column} for region {row['region']!r}")
