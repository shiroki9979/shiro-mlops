"""The import an operation runs before it reads ingested data (ADR-0021 §2.4, §2.5).

Training, monitoring, issuing, the hourly load derivation, the hand-off evaluation and the data
freeze all import through ``import_at_run_start``, so they share one retry and one rule for the
daily full comparison. It needs no Dagster, which the freeze runs without. It imports every
source and reports; what an unverified source means is for the operation to decide, by the
sources it reads. The waits and the time limit are timed here, outside ``pipelines/``, whose
modules never take the time themselves.
"""

import logging
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.raw_import.importer import ImportReport, import_raw_responses
from shiro_mlops.raw_import.lock import Deadline
from shiro_mlops.raw_import.object_sources import ObjectSource
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    ImportState,
    LastImport,
    SourceImportRecord,
    failure_reason,
    keep_last_import,
    read_import_records,
)

logger = logging.getLogger(__name__)

RETRY_WAIT_SECONDS = (10.0, 20.0, 40.0)
"""How long to wait before each further attempt while a source the operation reads is unreachable."""


class _NoObjectSourceError(Exception):
    """The settings do not say how to reach the objects; the message names what is missing."""


class ImportFailure(StrEnum):
    """Why a source is not verified for this run.

    The first two are the source's own import state. The other two say this run's import did
    not judge every source, whatever states it and earlier ones left.
    """

    UNREACHABLE = "unreachable"
    INCONSISTENT = "inconsistent"
    LOCK_NOT_ACQUIRED = "lock_not_acquired"
    IMPORT_FAILED = "import_failed"


@dataclass(frozen=True)
class ImportAttempt:
    """One attempt: how it ended, and the state of each source it left unverified.

    ``full_comparison`` is whether it was asked to list everything; ``error`` is set when it
    failed, and holds no key or password.
    """

    outcome: AttemptOutcome
    full_comparison: bool = False
    unverified: Mapping[str, ImportState] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class UnverifiedSource:
    """A source this run cannot count on, and why in words."""

    source_id: str
    failure: ImportFailure
    detail: str

    def __str__(self) -> str:
        return f"{self.source_id}: {self.failure.value} ({self.detail})"


@dataclass(frozen=True)
class RunStartImport:
    """What the import at the start of a run came to.

    ``reads`` are the sources the operation reads. ``records`` hold all six sources, in the
    source list's order, with the state and watermark the last attempt left.
    """

    reads: tuple[str, ...]
    attempts: tuple[ImportAttempt, ...]
    records: Mapping[str, SourceImportRecord]

    @property
    def outcome(self) -> AttemptOutcome:
        """How the last attempt ended. Unless it completed, ``records`` may be of earlier imports."""
        return self.attempts[-1].outcome

    def unverified(self, source_ids: Iterable[str] | None = None) -> tuple[UnverifiedSource, ...]:
        """The sources among ``source_ids`` (default ``reads``) that are not verified."""
        return tuple(
            found
            for source_id in (self.reads if source_ids is None else source_ids)
            if (found := self._unverified(source_id)) is not None
        )

    def _unverified(self, source_id: str) -> UnverifiedSource | None:
        last = self.attempts[-1]
        if self.outcome is AttemptOutcome.LOCK_NOT_ACQUIRED:
            return UnverifiedSource(
                source_id,
                ImportFailure.LOCK_NOT_ACQUIRED,
                "another import held the lock until the time limit",
            )
        if self.outcome is AttemptOutcome.FAILED:
            return UnverifiedSource(source_id, ImportFailure.IMPORT_FAILED, str(last.error))
        state = last.unverified.get(source_id)
        if state is None:
            return None
        status = self.records[source_id].status
        error = None if status is None else status.last_error
        return UnverifiedSource(
            source_id,
            ImportFailure(state.value),
            "no reason recorded" if error is None else f"{error.kind.value}: {error.message}",
        )


def import_at_run_start(
    engine: Engine,
    *,
    reads: Sequence[str],
    full_comparison_day: date | None,
    time_limit: timedelta | None = None,
    mirror_directory: Path | None = None,
    objects: ObjectSource | None = None,
    clock: Callable[[], datetime] = taiwan_now,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> RunStartImport:
    """Import every source, trying again while one of ``reads`` is unreachable.

    Only for a stack that imports: the caller asks ``Settings.raw_import_enabled`` before it
    touches anything. An import that cannot run, for want of a key or because the database failed
    it, is reported as ``AttemptOutcome.FAILED`` instead of raised, so each operation applies its
    own rule to it. What keeps one source from being stored is that source's state alone. Only an
    unreachable source is worth waiting for.

    Parameters
    ----------
    reads : Sequence[str]
        The source ids the operation reads; they are imported first.
    full_comparison_day : date | None
        The Taiwan date the operation runs for: the import compares everything unless every
        source was already compared in full on that day or later and the ones in ``reads``
        passed. ``None`` never asks for it, for an operation that is short of time.
    time_limit : timedelta | None
        Stop this long after the call, counting the lock, the attempts and the waits.
    mirror_directory : Path | None
        Where to keep the local copies (default: ``Settings.raw_responses_dir``).
    objects, clock, monotonic, sleep
        Replace S3, the clocks and the waits in tests.

    Raises
    ------
    SQLAlchemyError
        The sources' states cannot be read back after the last attempt: the database is still
        unavailable, and the operation could not read its data either.
    """
    deadline = Deadline.starting_now(time_limit, monotonic)

    def attempt() -> ImportAttempt:
        try:
            report = import_raw_responses(
                engine,
                _s3_through_the_mirror(mirror_directory) if objects is None else objects,
                locations=settings.cwa_locations,
                priority=reads,
                full_comparison=partial(_full_comparison_due, full_comparison_day, reads),
                time_limit=(
                    None
                    if time_limit is None
                    else timedelta(seconds=deadline.wait_seconds(time_limit.total_seconds()))
                ),
                clock=clock,
                monotonic=monotonic,
                sleep=sleep,
            )
        except (_NoObjectSourceError, SQLAlchemyError) as error:
            logger.warning("The import could not run: %s", type(error).__name__)
            return ImportAttempt(AttemptOutcome.FAILED, error=failure_reason(error))
        return _completed(report)

    attempts = [attempt()]
    for wait in RETRY_WAIT_SECONDS:
        if not _is_unreachable(attempts[-1], reads) or deadline.wait_seconds(wait) < wait:
            break
        logger.info("A source is unreachable; importing again in %g seconds", wait)
        sleep(wait)
        attempts.append(attempt())
    last = attempts[-1]
    if last.outcome is not AttemptOutcome.LOCK_NOT_ACQUIRED:
        keep_last_import(engine, LastImport(last.outcome, clock(), last.error))
    return RunStartImport(tuple(reads), tuple(attempts), read_import_records(engine))


def _s3_through_the_mirror(mirror_directory: Path | None) -> ObjectSource:
    # WHY-NOT(data_layer_s3): imported here, not at the top. It and raw_import.s3 load the AWS SDK,
    # which a stack that does not import never needs, and neither does lab/.
    from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError
    from shiro_mlops.raw_import.s3 import object_source_from_settings

    try:
        return object_source_from_settings(settings, directory=mirror_directory)
    except MissingDataLayerKeyError as error:
        raise _NoObjectSourceError(str(error)) from error


def _full_comparison_due(
    day: date | None, reads: Collection[str], records: Mapping[str, SourceImportRecord]
) -> bool:
    """Whether some source has had no full comparison on ``day`` or later, or one read failed it.

    Decided once the lock is held, so runs that started together do not all list everything. A
    source in ``reads`` blocks the operation until one passes, so it is repeated the same day;
    any other source waits for the next day's.
    """
    if day is None:
        return False
    return any(
        record.status is None
        or record.status.last_full_comparison_at is None
        or record.status.last_full_comparison_at.date() < day
        or (source_id in reads and not record.status.last_full_comparison_passed)
        for source_id, record in records.items()
    )


def _completed(report: ImportReport) -> ImportAttempt:
    if not report.lock_acquired:
        return ImportAttempt(AttemptOutcome.LOCK_NOT_ACQUIRED)
    return ImportAttempt(
        AttemptOutcome.COMPLETED,
        full_comparison=all(source.full_comparison for source in report.sources),
        unverified={
            source.source_id: source.status.state
            for source in report.sources
            if source.status.state is not ImportState.VERIFIED
        },
    )


def _is_unreachable(attempt: ImportAttempt, reads: Iterable[str]) -> bool:
    return any(attempt.unverified.get(source) is ImportState.UNREACHABLE for source in reads)
