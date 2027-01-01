"""The import at the start of a run: retries, time limit, daily full comparison (#594).

The importer is the real one on SQLite; only the objects, the waits and the clocks are fakes.
"""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from dagster import build_op_context
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.run_start_import import import_before_reading
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.run_start import (
    ImportFailure,
    RunStartImport,
    import_at_run_start,
)
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    ImportState,
    LastImport,
    keep_last_import,
    read_import_records,
    read_last_import,
)
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    FORECAST_089,
    OBSERVATIONS,
    REGIONS,
    T0,
    UNITS,
    FakeObjects,
    connection_lost_at_an_error,
    objects_holding,
    one_object_of_every_source,
    refuse_last_import,
    refuse_rows,
)
from tests.run_start_imports import Waiting

TODAY = date(2026, 12, 20)
NOW = datetime(2026, 12, 20, 9, 5)
READS = (REGIONS, OBSERVATIONS)

pytestmark = pytest.mark.usefixtures("s3_import_mode")


@pytest.fixture
def objects() -> FakeObjects:
    return objects_holding(one_object_of_every_source())


def _import(
    engine: Engine,
    objects: FakeObjects,
    waiting: Waiting | None = None,
    *,
    reads: tuple[str, ...] = READS,
    day: date | None = TODAY,
    now: datetime = NOW,
    time_limit: timedelta | None = None,
) -> RunStartImport:
    waiting = waiting or Waiting()
    return import_at_run_start(
        engine,
        reads=reads,
        full_comparison_day=day,
        time_limit=time_limit,
        objects=objects,
        clock=lambda: now,
        sleep=waiting.sleep,
        monotonic=waiting.monotonic,
    )


def test_nothing_is_imported_and_no_client_is_built_unless_importing_is_enabled(
    sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "")
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: pytest.fail("built a client"))

    imported = import_before_reading(
        build_op_context(),
        TimeSeriesRepository(sqlite_engine, auto_init=False),
        reads=READS,
        full_comparison_as_of=NOW,
    )

    assert imported is None
    assert {r.status for r in read_import_records(sqlite_engine).values()} == {None}
    assert read_last_import(sqlite_engine) is None


def test_every_source_is_imported_with_the_ones_read_first(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert [source_id for source_id, _ in objects.listings[:2]] == list(READS)
    assert len(objects.listings) == 6
    assert imported.unverified() == ()
    assert waiting.waits == []
    assert [attempt.outcome for attempt in imported.attempts] == [AttemptOutcome.COMPLETED]
    assert imported.records == read_import_records(sqlite_engine)
    assert imported.records[REGIONS].watermark == datetime(2026, 12, 20, 9, 0, 5)


def test_an_unreachable_source_is_tried_again_after_10_20_and_40_seconds_and_no_more(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    objects.failing_listings.add(OBSERVATIONS)
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert waiting.waits == [10, 20, 40]
    assert len(imported.attempts) == 4
    [unverified] = imported.unverified()
    assert (unverified.source_id, unverified.failure) == (OBSERVATIONS, ImportFailure.UNREACHABLE)
    assert "listing_failed" in unverified.detail


def test_a_source_that_recovers_between_attempts_counts_as_verified(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    objects.failing_listings.add(OBSERVATIONS)
    waiting = Waiting(then=lambda count: objects.failing_listings.clear() if count == 2 else None)

    imported = _import(sqlite_engine, objects, waiting)

    assert waiting.waits == [10, 20]
    assert imported.unverified() == ()
    assert [dict(attempt.unverified) for attempt in imported.attempts] == [
        {OBSERVATIONS: ImportState.UNREACHABLE},
        {OBSERVATIONS: ImportState.UNREACHABLE},
        {},
    ]
    assert read_last_import(sqlite_engine) == LastImport(AttemptOutcome.COMPLETED, NOW, None)


def test_only_the_last_attempt_is_kept(
    sqlite_engine: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first attempt completes with a source unreachable; the second loses the database."""
    _import(sqlite_engine, objects)
    objects.failing_listings.add(OBSERVATIONS)
    refuse_rows(monkeypatch, _another(objects, REGIONS))
    objects.failing_listings.add(REGIONS)
    waiting = Waiting(then=lambda count: objects.failing_listings.clear())

    with connection_lost_at_an_error(sqlite_engine):
        imported = _import(sqlite_engine, objects, waiting)

    assert [attempt.outcome for attempt in imported.attempts] == [
        AttemptOutcome.COMPLETED,
        AttemptOutcome.FAILED,
    ]
    last = read_last_import(sqlite_engine)
    assert last is not None and last.outcome is AttemptOutcome.FAILED


def test_an_inconsistent_source_is_not_tried_again(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    _import(sqlite_engine, objects)
    objects.overwrite(OBSERVATIONS)
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert waiting.waits == []
    [unverified] = imported.unverified()
    assert (unverified.source_id, unverified.failure) == (OBSERVATIONS, ImportFailure.INCONSISTENT)
    assert "object_changed" in unverified.detail


def test_a_source_the_operation_does_not_read_neither_waits_nor_counts(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    objects.failing_listings |= {UNITS, FORECAST_089}
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert waiting.waits == []
    assert imported.unverified() == ()
    assert [u.source_id for u in imported.unverified([*READS, FORECAST_089])] == [FORECAST_089]
    status = imported.records[UNITS].status
    assert status is not None and status.state is ImportState.UNREACHABLE


def _listed_everything(objects: FakeObjects) -> bool:
    """Whether the last import listed each source from its start."""
    return all(after is None for _, after in objects.listings[-6:])


def test_the_first_import_of_a_day_compares_everything_and_later_ones_only_the_recent(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    _import(sqlite_engine, objects, day=TODAY)
    _import(sqlite_engine, objects, day=TODAY, now=NOW + timedelta(hours=1))
    assert not _listed_everything(objects)

    tomorrow = NOW + timedelta(days=1)
    _import(sqlite_engine, objects, day=tomorrow.date(), now=tomorrow)

    assert _listed_everything(objects)


@pytest.mark.parametrize("unreadable", [False, True], ids=["changed", "unreadable"])
@pytest.mark.parametrize(
    ("source_id", "repeated"), [(OBSERVATIONS, True), (UNITS, False)], ids=["read", "not read"]
)
def test_a_full_comparison_that_did_not_pass_is_repeated_the_same_day_for_the_reads_alone(
    sqlite_engine: Engine,
    objects: FakeObjects,
    source_id: str,
    repeated: bool,
    unreadable: bool,
) -> None:
    """A source the operation does not read waits for the next day's comparison."""
    if unreadable:
        [failing] = [key for key in objects.objects if key.startswith(f"source={source_id}/")]
        objects.failing_reads.add(failing)
    else:
        import_raw_responses(
            sqlite_engine,
            objects,
            locations=settings.cwa_locations,
            clock=lambda: NOW - timedelta(days=1),
        )
        objects.overwrite(source_id)
    _import(sqlite_engine, objects)
    assert _listed_everything(objects)

    _import(sqlite_engine, objects, now=NOW + timedelta(hours=1))
    assert _listed_everything(objects) is repeated

    tomorrow = NOW + timedelta(days=1)
    _import(sqlite_engine, objects, day=tomorrow.date(), now=tomorrow)
    assert _listed_everything(objects)


def test_without_a_day_no_full_comparison_is_asked_for(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    _import(sqlite_engine, objects)
    tomorrow = NOW + timedelta(days=1)

    imported = _import(sqlite_engine, objects, day=None, now=tomorrow)

    assert not _listed_everything(objects)
    assert imported.attempts[-1].full_comparison is False


def test_a_lock_held_past_the_time_limit_leaves_every_source_read_unverified(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    _import(sqlite_engine, objects)
    waiting = Waiting()
    with import_lock(sqlite_engine, Deadline.starting_now(None, waiting.monotonic), waiting.sleep):
        imported = _import(
            sqlite_engine, objects, waiting, day=None, time_limit=timedelta(minutes=5)
        )

    assert waiting.seconds == 300
    assert [a.outcome for a in imported.attempts] == [AttemptOutcome.LOCK_NOT_ACQUIRED]
    assert [u.failure for u in imported.unverified()] == [ImportFailure.LOCK_NOT_ACQUIRED] * 2
    status = imported.records[REGIONS].status
    assert status is not None and status.state is ImportState.VERIFIED


@pytest.mark.parametrize(
    "earlier",
    [
        LastImport(AttemptOutcome.FAILED, NOW, "OperationalError"),
        LastImport(AttemptOutcome.COMPLETED, NOW, None),
    ],
    ids=["failed", "completed"],
)
def test_an_import_without_the_lock_leaves_the_record_of_the_last_one_alone(
    sqlite_engine: Engine, objects: FakeObjects, earlier: LastImport
) -> None:
    """The import that holds the lock records its own end."""
    keep_last_import(sqlite_engine, earlier)
    waiting = Waiting()

    with import_lock(sqlite_engine, Deadline.starting_now(None, waiting.monotonic), waiting.sleep):
        _import(
            sqlite_engine,
            objects,
            waiting,
            now=NOW + timedelta(hours=1),
            time_limit=timedelta(minutes=5),
        )

    assert read_last_import(sqlite_engine) == earlier


def test_no_wait_starts_that_would_outlast_the_time_limit(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    objects.failing_listings.add(OBSERVATIONS)
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting, time_limit=timedelta(seconds=25))

    assert waiting.waits == [10]
    assert len(imported.attempts) == 2


def test_a_missing_key_fails_the_import_without_failing_the_caller(
    sqlite_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    imported = import_at_run_start(
        sqlite_engine, reads=READS, full_comparison_day=TODAY, sleep=pytest.fail
    )

    [attempt] = imported.attempts
    assert attempt.outcome is AttemptOutcome.FAILED
    assert [u.failure for u in imported.unverified()] == [ImportFailure.IMPORT_FAILED] * 2
    assert "DATA_AWS_ACCESS_KEY_ID" in imported.unverified()[0].detail


def test_the_last_import_is_kept_whether_it_completed_or_could_not_run(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    """Every source still reads verified after the second import; only this tells it failed."""
    assert read_last_import(sqlite_engine) is None
    _import(sqlite_engine, objects)
    assert read_last_import(sqlite_engine) == LastImport(AttemptOutcome.COMPLETED, NOW, None)

    later = NOW + timedelta(hours=1)
    import_at_run_start(
        sqlite_engine, reads=READS, full_comparison_day=None, clock=lambda: later, sleep=pytest.fail
    )

    last = read_last_import(sqlite_engine)
    assert last is not None and last.error is not None
    assert (last.outcome, last.ended_at) == (AttemptOutcome.FAILED, later)
    assert "DATA_AWS_ACCESS_KEY_ID" in last.error
    records = read_import_records(sqlite_engine).values()
    assert {record.state for record in records} == {ImportState.VERIFIED}


def _another(objects: FakeObjects, source_id: str) -> RawResponseObject:
    """One more object of the source, an hour after the first."""
    added = next(
        obj
        for obj in one_object_of_every_source(T0 + timedelta(hours=1))
        if obj.metadata.source == source_id
    )
    objects.add(added)
    return added


def _refuse(
    patch: pytest.MonkeyPatch, objects: FakeObjects, refused: RawResponseObject, how: str
) -> None:
    """Let the object be read but not written: by the database, its driver or the mirror."""
    if how == "mirror":
        objects.unkeepable.add(refused.key)
        return
    nul = ValueError("A string literal cannot contain NUL (0x00) characters.")
    refuse_rows(patch, refused, nul if how == "driver" else None)


@pytest.mark.parametrize("how", ["database", "driver", "mirror"])
def test_a_write_failure_in_a_source_read_is_inconsistent_and_not_tried_again(
    sqlite_engine: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    refused = _another(objects, OBSERVATIONS)
    _refuse(monkeypatch, objects, refused, how)
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert [a.outcome for a in imported.attempts] == [AttemptOutcome.COMPLETED]
    assert waiting.waits == []
    [unverified] = imported.unverified()
    assert (unverified.source_id, unverified.failure) == (OBSERVATIONS, ImportFailure.INCONSISTENT)
    assert "write_failed" in unverified.detail and refused.key in unverified.detail


def test_a_database_lost_while_writing_fails_the_import_without_failing_the_caller(
    sqlite_engine: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch
) -> None:
    _import(sqlite_engine, objects)
    before = read_import_records(sqlite_engine)
    refused = _another(objects, REGIONS)
    _another(objects, OBSERVATIONS)

    with monkeypatch.context() as patch, connection_lost_at_an_error(sqlite_engine):
        refuse_rows(patch, refused)
        imported = _import(sqlite_engine, objects)

    assert [a.outcome for a in imported.attempts] == [AttemptOutcome.FAILED]
    assert {u.failure for u in imported.unverified()} == {ImportFailure.IMPORT_FAILED}
    assert imported.records == before
    failed = LastImport(AttemptOutcome.FAILED, NOW, "IntegrityError")
    assert read_last_import(sqlite_engine) == failed

    later = NOW + timedelta(hours=1)
    _import(sqlite_engine, objects, now=later)

    assert read_last_import(sqlite_engine) == LastImport(AttemptOutcome.COMPLETED, later, None)


@pytest.mark.parametrize("runnable", [True, False], ids=["completed", "failed"])
def test_a_record_that_cannot_be_written_changes_no_outcome_and_warns_once(
    sqlite_engine: Engine,
    objects: FakeObjects,
    caplog: pytest.LogCaptureFixture,
    runnable: bool,
) -> None:
    def outcome() -> tuple[RunStartImport, list[str]]:
        caplog.clear()
        imported = import_at_run_start(
            sqlite_engine,
            reads=READS,
            full_comparison_day=None,
            objects=objects if runnable else None,
            clock=lambda: NOW,
        )
        return imported, [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

    outcome()
    recorded, warnings = outcome()
    refuse_last_import(sqlite_engine)

    unrecorded, warnings_then = outcome()

    assert unrecorded == recorded
    assert warnings_then == [*warnings, "Cannot record how the import ended: IntegrityError"]


@pytest.mark.parametrize("how", ["database", "driver", "mirror"])
def test_a_write_failure_in_a_source_not_read_leaves_the_reads_verified(
    sqlite_engine: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _import(sqlite_engine, objects)
    refused = _another(objects, UNITS)
    _refuse(monkeypatch, objects, refused, how)
    waiting = Waiting()

    imported = _import(sqlite_engine, objects, waiting)

    assert imported.outcome is AttemptOutcome.COMPLETED
    assert imported.unverified() == ()
    assert waiting.waits == []
    [unread] = imported.unverified([UNITS])
    assert unread.failure is ImportFailure.INCONSISTENT
    assert "write_failed" in unread.detail and refused.key in unread.detail


def test_the_mirror_directory_can_be_the_callers(
    sqlite_engine: Engine,
    objects: FakeObjects,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Path | None] = []

    def source(_settings: object, *, directory: Path | None = None) -> FakeObjects:
        asked.append(directory)
        return objects

    monkeypatch.setattr("shiro_mlops.raw_import.s3.object_source_from_settings", source)

    import_at_run_start(
        sqlite_engine, reads=READS, full_comparison_day=TODAY, mirror_directory=tmp_path
    )

    assert asked == [tmp_path]
