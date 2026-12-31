"""The import ledger (匯入帳本, ADR-0021 §2.4): what became of every raw-response object.

One row per object, keyed by its object key and written in the transaction that writes the
object's rows. Import times strictly increase from one transaction to the next, even if the
clock stands still or steps back, so "imported after" a time taken from the ledger misses nothing.
Instants are handed back in Taiwan-local time, as every store does.
"""

from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import RowMapping, String, bindparam, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.storage_time import (
    from_storage_time,
    from_storage_time_or_none,
    to_storage_time,
    to_storage_time_or_none,
)
from shiro_mlops.data.repository_utils import deserialize_raw_payload, serialize_raw_payload

LEDGER_TABLE = "raw_import_object"
_KEYS_PER_QUERY = 500


class ImportOutcome(StrEnum):
    """What an object gave: at least one row, or none at all."""

    IMPORTED = "imported"
    UNPARSEABLE = "unparseable"


@dataclass(frozen=True)
class LedgerEntry:
    """One object's ledger row.

    ``slot`` is set on Taipower objects only. ``fetched_at`` is ``None`` only when neither the
    metadata nor the key states a fetch time. ``warnings`` name what an imported object lacked.
    """

    key: str
    source_id: str
    etag: str
    size: int
    fetched_at: datetime | None
    slot: datetime | None
    outcome: ImportOutcome
    unparseable_reason: str | None
    warnings: tuple[str, ...]
    imported_at: datetime


class ImportLedger:
    """Reads the ledger; only the import writes it."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def entries_imported_after(
        self, moment: datetime | None, *, source_ids: Collection[str] | None = None
    ) -> list[LedgerEntry]:
        """Objects whose import time is after the Taiwan-local ``moment``, oldest import first.

        ``None`` reads every object. Take ``moment`` from ``latest_import_time`` rather than the
        clock: an import still committing carries a time from before its commit. An object that
        was parsed again carries the time of the later import.
        """
        clauses, params = ["1=1"], dict[str, Any]()
        if moment is not None:
            clauses.append("imported_at > :moment")
            params["moment"] = to_storage_time(moment)
        query = f"SELECT * FROM {LEDGER_TABLE} WHERE {' AND '.join(clauses)}"
        statement = text(query)
        if source_ids is not None:
            statement = text(f"{query} AND source_id IN :source_ids").bindparams(
                bindparam("source_ids", expanding=True, type_=String)
            )
            params["source_ids"] = sorted(source_ids)
        with self._engine.connect() as conn:
            rows = conn.execute(statement, params).mappings().all()
        return sorted(
            (_entry(row) for row in rows), key=lambda entry: (entry.imported_at, entry.key)
        )

    def latest_import_time(self) -> datetime | None:
        """The import time of the last committed object, or ``None`` on an empty ledger."""
        with self._engine.connect() as conn:
            return latest_import_time(conn)


def latest_import_time(conn: Connection) -> datetime | None:
    """``ImportLedger.latest_import_time`` inside the caller's transaction."""
    return from_storage_time_or_none(
        conn.execute(text(f"SELECT MAX(imported_at) FROM {LEDGER_TABLE}")).scalar()
    )


def watermarks(conn: Connection) -> dict[str, datetime]:
    """Each source's import watermark (匯入水位): the latest fetch time in the ledger."""
    rows = conn.execute(
        text(
            f"SELECT source_id, MAX(fetched_at) AS watermark FROM {LEDGER_TABLE} "
            "WHERE fetched_at IS NOT NULL GROUP BY source_id"
        )
    ).all()
    return {
        row.source_id: from_storage_time(row.watermark, column=f"{LEDGER_TABLE}.fetched_at")
        for row in rows
    }


@dataclass(frozen=True)
class RecordedObject:
    """The part of a ledger row a listing is compared with."""

    etag: str
    size: int
    outcome: ImportOutcome


def recorded_objects(
    conn: Connection, source_id: str, keys: Sequence[str] | None = None
) -> dict[str, RecordedObject]:
    """The source's recorded objects by key: those among ``keys``, or every one."""
    select = (
        f"SELECT object_key, etag, size_bytes, outcome FROM {LEDGER_TABLE} "
        "WHERE source_id = :source_id"
    )
    rows = (
        conn.execute(text(select), {"source_id": source_id}).all()
        if keys is None
        else list(_rows_by_key(conn, select, source_id, keys))
    )
    return {
        row.object_key: RecordedObject(row.etag, row.size_bytes, ImportOutcome(row.outcome))
        for row in rows
    }


def _rows_by_key(
    conn: Connection, select: str, source_id: str, keys: Sequence[str]
) -> Iterator[Any]:
    # WHY-NOT(statement): not `object_key > :start`. PostgreSQL compares text by the database's
    # collation, whose order differs from the byte order keys are listed in.
    statement = text(f"{select} AND object_key IN :keys").bindparams(
        bindparam("keys", expanding=True, type_=String)
    )
    for start in range(0, len(keys), _KEYS_PER_QUERY):
        chunk = list(keys[start : start + _KEYS_PER_QUERY])
        yield from conn.execute(statement, {"source_id": source_id, "keys": chunk})


def unparseable_count(conn: Connection, source_id: str) -> int:
    """How many of the source's objects are recorded as unparseable."""
    return int(
        conn.execute(
            text(
                f"SELECT COUNT(*) FROM {LEDGER_TABLE} "
                "WHERE source_id = :source_id AND outcome = :outcome"
            ),
            {"source_id": source_id, "outcome": ImportOutcome.UNPARSEABLE.value},
        ).scalar_one()
    )


_COLUMNS = (
    "object_key",
    "source_id",
    "etag",
    "size_bytes",
    "fetched_at",
    "slot",
    "outcome",
    "unparseable_reason",
    "warnings",
    "imported_at",
)


def record_objects(conn: Connection, entries: Iterable[LedgerEntry]) -> None:
    """Write the entries, replacing the row of an object that was parsed again."""
    records = [
        {
            "object_key": entry.key,
            "source_id": entry.source_id,
            "etag": entry.etag,
            "size_bytes": entry.size,
            "fetched_at": to_storage_time_or_none(entry.fetched_at),
            "slot": to_storage_time_or_none(entry.slot),
            "outcome": entry.outcome.value,
            "unparseable_reason": entry.unparseable_reason,
            "warnings": serialize_raw_payload(list(entry.warnings)),
            "imported_at": to_storage_time(entry.imported_at),
        }
        for entry in entries
    ]
    if records:
        conn.execute(
            text(
                f"INSERT INTO {LEDGER_TABLE} ({', '.join(_COLUMNS)}) "
                f"VALUES ({', '.join(f':{column}' for column in _COLUMNS)}) "
                "ON CONFLICT (object_key) DO UPDATE SET "
                + ", ".join(f"{column} = EXCLUDED.{column}" for column in _COLUMNS[1:])
            ),
            records,
        )


def _entry(row: RowMapping) -> LedgerEntry:
    return LedgerEntry(
        key=row["object_key"],
        source_id=row["source_id"],
        etag=row["etag"],
        size=row["size_bytes"],
        fetched_at=from_storage_time_or_none(row["fetched_at"]),
        slot=from_storage_time_or_none(row["slot"]),
        outcome=ImportOutcome(row["outcome"]),
        unparseable_reason=row["unparseable_reason"],
        warnings=tuple(deserialize_raw_payload(row["warnings"])),
        imported_at=from_storage_time(row["imported_at"], column=f"{LEDGER_TABLE}.imported_at"),
    )
