"""Import raw responses into the ingestion tables, verify them source by source, and rebuild.

One path serves the ordinary import, the rebuild and the second parse of unparseable objects.
For each source it lists objects, reads and parses the ones the ledger lacks in fetch-time order,
and commits their rows and ledger rows together, a few objects at a time. Whatever stops it, the
committed objects stay usable and the next import goes on from them. An object whose rows cannot
be written, or that cannot be kept in the mirror, stops its own source there and no other; only a
lost connection, which takes the import lock with it, ends the whole import. The rules a source's
state follows are in docs/reference/data-contracts.md.
"""

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.storage_time import from_storage_time, to_storage_time
from shiro_mlops.raw_import.declarations import Locations
from shiro_mlops.raw_import.examination import ExaminedObject, examine, storable_text
from shiro_mlops.raw_import.ingestion_tables import clear_ingestion_tables, holds_rows_of
from shiro_mlops.raw_import.ledger import (
    ImportOutcome,
    RecordedObject,
    latest_import_time,
    record_objects,
    recorded_objects,
    unparseable_count,
)
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.object_sources import (
    ListedObject,
    ListingFailedError,
    MirrorWriteError,
    ObjectSource,
    SourceUnreachableError,
    UnverifiedObjectError,
)
from shiro_mlops.raw_import.status import (
    ImportErrorKind,
    ImportProblem,
    ImportState,
    ImportStatus,
    SourceImportRecord,
    import_records,
    record_status,
)
from shiro_mlops.raw_import.success_report import report_import
from shiro_mlops.raw_responses.objects import object_key
from shiro_mlops.raw_responses.sources import Source, load_sources

logger = logging.getLogger(__name__)

DEFAULT_LOOK_BACK = timedelta(hours=24)
OBJECTS_PER_TRANSACTION = 20
_CLOCK_STEP = timedelta(microseconds=1)
_LEFT_UNREACHABLE = frozenset(
    {ImportErrorKind.LISTING_FAILED, ImportErrorKind.READ_FAILED, ImportErrorKind.OFFLINE}
)

FullComparison = bool | Callable[[Mapping[str, SourceImportRecord]], bool]


class RebuildRefusedError(RuntimeError):
    """The rebuild stopped before emptying anything, because it could not have filled it again."""


@dataclass(frozen=True)
class Coverage:
    """The fetch times, and on Taipower the slots, of the objects one import newly stored."""

    first_fetched_at: datetime
    last_fetched_at: datetime
    first_slot: datetime | None
    last_slot: datetime | None


@dataclass(frozen=True)
class SourceReport:
    """What one import did for one source, and the state it left it in.

    ``newly_imported``, ``unparseable`` and ``with_warnings`` count the objects this import
    recorded; ``status.unparseable_count`` counts the whole ledger. ``unlisted_keys`` are in the
    ledger but not in a full listing; they change no state.
    """

    source_id: str
    status: ImportStatus
    full_comparison: bool
    newly_imported: int
    unparseable: int
    with_warnings: int
    coverage: Coverage | None
    stopped_by_time_limit: bool
    unlisted_keys: tuple[str, ...]


@dataclass(frozen=True)
class ImportReport:
    """One report per source, in the order they were imported.

    Without the lock nothing was imported and no state changed: ``sources`` is empty.
    """

    lock_acquired: bool
    sources: tuple[SourceReport, ...]

    @property
    def all_verified(self) -> bool:
        return self.lock_acquired and all(
            report.status.state is ImportState.VERIFIED for report in self.sources
        )

    @property
    def stopped_by_time_limit(self) -> bool:
        return any(report.stopped_by_time_limit for report in self.sources)


def import_raw_responses(
    engine: Engine,
    objects: ObjectSource,
    *,
    locations: Locations,
    priority: Sequence[str] = (),
    full_comparison: FullComparison = False,
    reparse: bool = False,
    rebuild: bool = False,
    look_back: timedelta = DEFAULT_LOOK_BACK,
    time_limit: timedelta | None = None,
    clock: Callable[[], datetime] = taiwan_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    objects_per_transaction: int = OBJECTS_PER_TRANSACTION,
) -> ImportReport:
    """Import every source of the source list into ``engine``'s database under its import lock.

    The import is then reported to ``shiro_mlops.raw_import.success_report``, which decides
    whether to send the success signal. Without the lock there is nothing to report.

    Parameters
    ----------
    objects : ObjectSource
        Where the objects are listed and read (``shiro_mlops.raw_import.s3``).
    locations : Locations
        The CWA stations and townships to keep. Imported objects are not parsed again when these
        change; a rebuild does that.
    priority : Sequence[str]
        Source ids to import first, in this order. The rest follow in the source list's order.
    full_comparison : FullComparison
        Whether to list every object instead of the recent ones. A callable decides once the lock
        is held, from the records as they are then, so imports that waited for one another do not
        all repeat the comparison.
    reparse : bool
        Also parse again the objects the ledger holds as unparseable.
    rebuild : bool
        Empty the ingestion tables first, then import into them from nothing.
    look_back : timedelta
        How far before a source's import watermark an ordinary listing starts.
    time_limit : timedelta | None
        Stop this long after the call, waiting for the lock and sending the success signal
        included.
    clock : Callable[[], datetime]
        Taiwan-local now, for import times and states.
    monotonic, sleep
        The time limit's clock and the wait between attempts at the lock.
    objects_per_transaction : int
        How many consecutive objects one transaction commits at most.

    Raises
    ------
    ValueError
        ``priority`` names an unknown source; nothing was read or changed.
    RebuildRefusedError
        ``rebuild`` was asked for and the objects cannot be listed, there are none, or a source
        whose rows the database holds has none; nothing was emptied.
    """
    sources = _in_order(priority)
    deadline = Deadline.starting_now(time_limit, monotonic)
    ensure_timescale_hypertables(engine)
    with import_lock(engine, deadline, sleep) as conn:
        if conn is None:
            logger.warning("Another import holds the lock; nothing was imported")
            return ImportReport(lock_acquired=False, sources=())
        with conn.begin():
            ledger_clock = _LedgerClock(clock, latest_import_time(conn))
        if rebuild:
            _empty_before_rebuild(conn, objects, sources, deadline)
        with conn.begin():
            records = import_records(conn)
        full = full_comparison(records) if callable(full_comparison) else full_comparison
        run = _Import(
            conn=conn,
            objects=objects,
            locations=locations,
            deadline=deadline,
            clock=clock,
            ledger_clock=ledger_clock,
            full_comparison=full,
            reparse=reparse,
            look_back=look_back,
            objects_per_transaction=objects_per_transaction,
        )
        report = ImportReport(
            lock_acquired=True,
            sources=tuple(run.import_source(source, records[source.id]) for source in sources),
        )
    report_import(engine, objects, report, deadline)
    return report


def _in_order(priority: Sequence[str]) -> list[Source]:
    sources = load_sources()
    unknown = sorted(set(priority) - set(sources))
    if unknown:
        raise ValueError(f"unknown source ids {unknown}; known ids: {', '.join(sources)}")
    return [sources[source_id] for source_id in dict.fromkeys([*priority, *sources])]


def _empty_before_rebuild(
    conn: Connection, objects: ObjectSource, sources: Sequence[Source], deadline: Deadline
) -> None:
    """Empty the ingestion tables once it is known that every source's rows can be filled again."""
    try:
        without_objects = [
            source.id
            for source in sources
            if next(iter(objects.list_objects(source, None)), None) is None
        ]
    except SourceUnreachableError as error:
        raise RebuildRefusedError(f"nothing was emptied: {error}") from error
    if len(without_objects) == len(sources):
        raise RebuildRefusedError("nothing was emptied: there is no object to rebuild from")
    with conn.begin():
        lost = [source_id for source_id in without_objects if holds_rows_of(conn, source_id)]
    if lost:
        raise RebuildRefusedError(
            "nothing was emptied: the database holds rows of sources that have no object to "
            f"rebuild them from: {', '.join(lost)}"
        )
    if deadline.passed():
        raise RebuildRefusedError("nothing was emptied: the time limit had already passed")
    with conn.begin():
        clear_ingestion_tables(conn)


class _LedgerClock:
    """Import times that strictly increase, whatever the clock does and across a rebuild."""

    def __init__(self, clock: Callable[[], datetime], latest: datetime | None) -> None:
        self._clock = clock
        self._latest = None if latest is None else to_storage_time(latest)

    def next(self) -> datetime:
        moment = to_storage_time(self._clock())
        if self._latest is not None:
            moment = max(moment, self._latest + _CLOCK_STEP)
        self._latest = moment
        return from_storage_time(moment, column="imported_at")


class _TimeLimitReachedError(Exception):
    """The deadline passed; what was committed stays."""


class _RowsNotWrittenError(Exception):
    """One object's rows could not be written; the message holds no value and no SQL."""


@dataclass
class _Progress:
    """What one source's import has done so far.

    It keeps no examined object: a rebuild reads every object there is, each with its rows.
    """

    full: bool
    listed: list[ListedObject] | None = None
    newly_imported: int = 0
    with_warnings: int = 0
    unparseable: int = 0
    unverified: int = 0
    coverage: Coverage | None = None
    failure: tuple[ImportErrorKind, str] | None = None

    @property
    def recorded(self) -> int:
        """How many objects this import wrote to the ledger."""
        return self.newly_imported + self.unparseable

    def count(self, committed: Iterable[ExaminedObject]) -> None:
        for item in committed:
            if item.write_rows is None:
                self.unparseable += 1
                continue
            self.newly_imported += 1
            self.with_warnings += bool(item.warnings)
            if item.fetched_at is not None:
                self.coverage = _extended(self.coverage, item.fetched_at, item.slot)


def _extended(coverage: Coverage | None, fetched_at: datetime, slot: datetime | None) -> Coverage:
    if coverage is None:
        return Coverage(fetched_at, fetched_at, slot, slot)
    slots = [at for at in (coverage.first_slot, coverage.last_slot, slot) if at is not None]
    return Coverage(
        min(coverage.first_fetched_at, fetched_at),
        max(coverage.last_fetched_at, fetched_at),
        min(slots, default=None),
        max(slots, default=None),
    )


@dataclass(frozen=True)
class _Comparison:
    """A listing held against the ledger once the import of its source has ended."""

    missing: int
    changed: tuple[str, ...]
    unlisted: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.missing and not self.changed


@dataclass(frozen=True)
class _Import:
    """One import of every source on the connection that holds the lock."""

    conn: Connection
    objects: ObjectSource
    locations: Locations
    deadline: Deadline
    clock: Callable[[], datetime]
    ledger_clock: _LedgerClock
    full_comparison: bool
    reparse: bool
    look_back: timedelta
    objects_per_transaction: int

    def import_source(self, source: Source, record: SourceImportRecord) -> SourceReport:
        after = self._listing_start(source, record.watermark)
        progress = _Progress(full=after is None)
        try:
            progress.listed = self._list(source, after)
            self._import_pending(source, self._pending(source, progress), progress)
        except _TimeLimitReachedError:
            progress.failure = (
                ImportErrorKind.TIME_LIMIT,
                "the time limit passed before every object was imported",
            )
        except SourceUnreachableError as error:
            kind = (
                ImportErrorKind.LISTING_FAILED
                if isinstance(error, ListingFailedError)
                else ImportErrorKind.READ_FAILED
            )
            progress.failure = (kind, str(error))
        except (_RowsNotWrittenError, MirrorWriteError) as error:
            progress.failure = (ImportErrorKind.WRITE_FAILED, storable_text(str(error)))
            logger.warning("%s stopped: %s", source.id, progress.failure[1])
        return self._conclude(source, record, progress)

    def _listing_start(self, source: Source, watermark: datetime | None) -> str | None:
        """The key to list after, or ``None`` to list everything; a listing leaves its start out."""
        if self.full_comparison or watermark is None:
            return None
        return object_key(source, to_storage_time(watermark) - self.look_back - _CLOCK_STEP)

    def _list(self, source: Source, after: str | None) -> list[ListedObject]:
        listed = []
        self._stop_at_deadline()
        for item in self.objects.list_objects(source, after):
            listed.append(item)
            self._stop_at_deadline()
        return listed

    def _pending(self, source: Source, progress: _Progress) -> list[ListedObject]:
        """The objects to read, in key order, which is fetch-time order."""
        listed = {item.key: item for item in progress.listed or ()}
        with self.conn.begin():
            recorded = recorded_objects(
                self.conn, source.id, None if self.reparse or progress.full else list(listed)
            )
        pending = {key: item for key, item in listed.items() if key not in recorded}
        if self.reparse:
            pending |= {
                key: listed.get(key, ListedObject(key, item.etag, item.size))
                for key, item in recorded.items()
                if item.outcome is ImportOutcome.UNPARSEABLE
            }
        return [pending[key] for key in sorted(pending)]

    def _import_pending(
        self, source: Source, pending: list[ListedObject], progress: _Progress
    ) -> None:
        examined: list[ExaminedObject] = []
        try:
            for listed in pending:
                self._stop_at_deadline()
                try:
                    examined.append(examine(source, listed, self.objects, self.locations))
                except UnverifiedObjectError:
                    progress.unverified += 1
                if len(examined) >= self.objects_per_transaction:
                    self._commit(examined, progress)
                    examined = []
        except (_TimeLimitReachedError, SourceUnreachableError, MirrorWriteError):
            self._commit(examined, progress)
            raise
        self._commit(examined, progress)

    def _commit(self, examined: list[ExaminedObject], progress: _Progress) -> None:
        """Write the objects in one transaction or, if it fails, one by one up to the failing one."""
        if not examined:
            return
        try:
            self._write(examined)
        # WHY-NOT(Exception): not SQLAlchemyError alone. What the driver cannot send, such as a NUL
        # in a string, it rejects with a ValueError of its own.
        except Exception as error:
            if self._connection_lost(error):
                raise
            if len(examined) == 1:
                raise _RowsNotWrittenError(
                    f"cannot write the rows of {examined[0].listed.key}: {_described(error)}"
                ) from error
            for item in examined:
                self._commit([item], progress)
            return
        progress.count(examined)

    def _write(self, examined: list[ExaminedObject]) -> None:
        """Write the objects' rows and their ledger rows in one transaction."""
        with self.conn.begin():
            for item in examined:
                if item.write_rows is not None:
                    item.write_rows(self.conn)
            imported_at = self.ledger_clock.next()
            record_objects(self.conn, [item.ledger_entry(imported_at) for item in examined])

    def _connection_lost(self, error: Exception) -> bool:
        """Whether the session holding the import lock is gone.

        SQLAlchemy would reconnect at the next statement, and the import would go on writing
        without the lock.
        """
        return (
            self.conn.invalidated
            or self.conn.closed
            or (isinstance(error, DBAPIError) and error.connection_invalidated)
        )

    def _stop_at_deadline(self) -> None:
        if self.deadline.passed():
            raise _TimeLimitReachedError

    def _conclude(
        self, source: Source, record: SourceImportRecord, progress: _Progress
    ) -> SourceReport:
        """Judge the source's state from what was listed and what the ledger now holds."""
        with self.conn.begin():
            comparison = self._compare(source, progress)
            status = self._judged(record.status, progress, comparison)
            status = replace(status, unparseable_count=unparseable_count(self.conn, source.id))
            record_status(self.conn, source.id, status)
        report = SourceReport(
            source_id=source.id,
            status=status,
            full_comparison=progress.full,
            newly_imported=progress.newly_imported,
            unparseable=progress.unparseable,
            with_warnings=progress.with_warnings,
            coverage=progress.coverage,
            stopped_by_time_limit=(
                progress.failure is not None and progress.failure[0] is ImportErrorKind.TIME_LIMIT
            ),
            unlisted_keys=() if comparison is None else comparison.unlisted,
        )
        logger.info(
            "%s is %s: %s objects imported, %s unparseable, %s with warnings",
            source.id,
            status.state,
            report.newly_imported,
            report.unparseable,
            report.with_warnings,
        )
        return report

    def _compare(self, source: Source, progress: _Progress) -> _Comparison | None:
        """``None`` when the listing did not complete or, offline, is not the original's."""
        if progress.listed is None or self.objects.offline:
            return None
        listed = {item.key: item for item in progress.listed}
        recorded = recorded_objects(self.conn, source.id, None if progress.full else list(listed))
        return _Comparison(
            missing=len(listed.keys() - recorded.keys()),
            changed=tuple(
                key
                for key, item in listed.items()
                if key in recorded and _differs(recorded[key], item)
            ),
            unlisted=tuple(sorted(recorded.keys() - listed.keys())) if progress.full else (),
        )

    def _judged(
        self, previous: ImportStatus | None, progress: _Progress, comparison: _Comparison | None
    ) -> ImportStatus:
        now = self.clock()
        status = previous or ImportStatus(ImportState.INCONSISTENT, None, None, None, None, 0)
        if progress.full and comparison is not None:
            status = replace(
                status,
                last_full_comparison_at=now,
                last_full_comparison_passed=comparison.passed,
            )
        # WHY-NOT(offline): the mirror cannot tell which objects it lacks, and a damaged copy is
        # left out. Once a later object is recorded, either kind is behind the watermark, where
        # no incremental listing looks again.
        if self.objects.offline and (progress.recorded or progress.unverified):
            status = replace(status, last_full_comparison_passed=False)
        problem = self._problem(progress, comparison, status)
        if problem is None:
            return replace(status, state=ImportState.VERIFIED, last_verified_at=now)
        kind, message = problem
        return replace(
            status,
            state=(
                ImportState.UNREACHABLE if kind in _LEFT_UNREACHABLE else ImportState.INCONSISTENT
            ),
            last_error=ImportProblem(now, kind, message),
        )

    def _problem(
        self, progress: _Progress, comparison: _Comparison | None, status: ImportStatus
    ) -> tuple[ImportErrorKind, str] | None:
        """The first reason, most telling first, why the source is not verified."""
        if self.objects.offline:
            details = ["only the local mirror was read"]
            if progress.unverified:
                details.append(f"{progress.unverified} damaged copies were left out")
            if progress.failure is not None:
                details.append(progress.failure[1])
            return ImportErrorKind.OFFLINE, "; ".join(details)
        if progress.failure is not None:
            return progress.failure
        if comparison is not None and comparison.changed:
            return ImportErrorKind.OBJECT_CHANGED, (
                f"{len(comparison.changed)} objects differ from the ledger in ETag or size, "
                f"the first is {comparison.changed[0]}"
            )
        if not status.last_full_comparison_passed:
            return ImportErrorKind.FULL_COMPARISON_NOT_PASSED, (
                "no full comparison has passed since the ledger was started or last found "
                "incomplete; import with a full comparison"
            )
        return None


def _described(error: Exception) -> str:
    """The error's type and SQLSTATE; its text can quote the values it was given."""
    state = getattr(error.orig, "pgcode", None) if isinstance(error, DBAPIError) else None
    name = type(error).__name__
    return name if state is None else f"{name}, SQLSTATE {state}"


def _differs(recorded: RecordedObject, listed: ListedObject) -> bool:
    return (recorded.etag, recorded.size) != (listed.etag, listed.size)
