"""The hours of the hourly actual load that imported regional snapshots still call for.

Any operation's import may bring regional objects in, usually not the derivation's own, and
after an outage they reach back further than its window (ADR-0021 §2.5). So the hours are found
in the ledger: those of every object imported since the marker (推算記號), the import time up
to which a derivation has covered the ledger. Reads and writes only the database.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.constants import NATIONWIDE_SUBJECT
from shiro_mlops.core.storage_time import from_storage_time_or_none, to_storage_time
from shiro_mlops.data.hourly_actual_load import ONE_HOUR, floor_to_hour
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.raw_import.ledger import ImportLedger, ImportOutcome, LedgerEntry

MARKER_TABLE = "hourly_load_import_marker"


@dataclass(frozen=True)
class ImportedHours:
    """Completed hours, oldest first, whose samples newly imported objects may have changed.

    ``through`` is the import time that deriving them brings the marker to, ``None`` when it
    stays where it is.
    """

    hours: tuple[datetime, ...]
    through: datetime | None


class DerivationBacklog:
    """What the ledger holds that the hourly load derivation has not covered yet.

    ``settle`` what ``pending`` returned once its hours are written. If the derivation fails in
    between, the next one is handed the same hours again; deriving an hour twice is harmless.
    """

    def __init__(self, engine: Engine, *, source_ids: Sequence[str]) -> None:
        """``source_ids`` are the sources the load derives from."""
        self._engine = engine
        self._source_ids = source_ids
        self._ledger = ImportLedger(engine)
        self._snapshots = TaipowerRegionalSupplyDemandRepository(engine=engine, auto_init=False)

    def pending(self, evaluated_at: datetime) -> ImportedHours:
        """The hours completed by ``evaluated_at`` that objects imported since the marker touch.

        Without a marker that is every hour the ledger reaches.
        """
        completed_before = floor_to_hour(evaluated_at)
        entries = self._ledger.entries_imported_after(self._marker(), source_ids=self._source_ids)
        slots = {
            entry.slot
            for entry in entries
            if entry.outcome is ImportOutcome.IMPORTED and entry.slot is not None
        }
        return ImportedHours(
            hours=tuple(
                sorted(hour for hour in self._hours(slots) if hour + ONE_HOUR <= completed_before)
            ),
            through=_covered_through(entries, completed_before),
        )

    def settle(self, imported: ImportedHours) -> None:
        """Record that a derivation covered ``imported``."""
        if imported.through is None:
            return
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    f"INSERT INTO {MARKER_TABLE} (subject, imported_through) "
                    "VALUES (:subject, :through) ON CONFLICT (subject) "
                    "DO UPDATE SET imported_through = EXCLUDED.imported_through"
                ),
                {"subject": NATIONWIDE_SUBJECT, "through": to_storage_time(imported.through)},
            )

    def _marker(self) -> datetime | None:
        with self._engine.connect() as conn:
            return from_storage_time_or_none(
                conn.execute(
                    text(f"SELECT imported_through FROM {MARKER_TABLE} WHERE subject = :subject"),
                    {"subject": NATIONWIDE_SUBJECT},
                ).scalar()
            )

    def _hours(self, slots: set[datetime]) -> set[datetime]:
        """The hours of the source times in ``slots``, and each slot's own hour and the one before.

        The last two are for a source time no longer stored: a later response in the same slot
        replaced it, and its hour lost a sample.
        """
        around = {floor_to_hour(slot) for slot in slots}
        around |= {hour - ONE_HOUR for hour in around}
        return around | {floor_to_hour(at) for at in self._snapshots.source_times(slots)}


def _covered_through(entries: Sequence[LedgerEntry], completed_before: datetime) -> datetime | None:
    """The last import time that deriving the hours before ``completed_before`` covers.

    ``entries`` come oldest import first. The hour that begins at ``completed_before`` is not
    derived yet. While it is still running, the next tick's window derives it. An object imported
    after its end shows a run long after its tick, an old tick run again or one that waited: no
    later window need reach that hour, so the marker stops short of the first object fetched in
    it or later.
    """
    if all(entry.imported_at < completed_before + ONE_HOUR for entry in entries):
        return entries[-1].imported_at if entries else None
    left_out = next(
        (
            entry.imported_at
            for entry in entries
            if entry.slot is not None and entry.slot >= completed_before
        ),
        None,
    )
    covered = [
        entry.imported_at for entry in entries if left_out is None or entry.imported_at < left_out
    ]
    return covered[-1] if covered else None
