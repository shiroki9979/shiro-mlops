"""The import at the start of a run: retries, time limit, daily full comparison (#594).

The importer is the real one on SQLite; only the objects, the waits and the clocks are fakes.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.object_sources import MirrorWriteError
from shiro_mlops.raw_import.run_start import (
    AttemptOutcome,
    ImportFailure,
    RunStartImport,
    import_at_run_start,
)
from shiro_mlops.raw_import.status import ImportState, read_import_records
from tests.raw_import_objects import (
    FORECAST_089,
    OBSERVATIONS,
    REGIONS,
    UNITS,
    FakeObjects,
    objects_holding,
    one_object_of_every_source,
)

TODAY = date(2026, 12, 20)
NOW = datetime(2026, 12, 20, 9, 5)
READS = (REGIONS, OBSERVATIONS)


@dataclass
class Waiting:
    """A sleep that moves the monotonic clock and may change the world while it waits."""

    seconds: float = 0.0
    waits: list[float] = field(default_factory=list)
    then: Callable[[int], None] = lambda count: None

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.seconds += seconds
        self.then(len(self.waits))

    def monotonic(self) -> float:
        return self.seconds


@pytest.fixture(autouse=True)
def bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")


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
    imported = import_at_run_start(
        engine,
        reads=reads,
        full_comparison_day=day,
        time_limit=time_limit,
        objects=objects,
        clock=lambda: now,
        sleep=waiting.sleep,
        monotonic=waiting.monotonic,
    )
    assert imported is not None
    return imported


def _change_an_object(objects: FakeObjects, source_id: str) -> None:
    """Make the listing disagree with the ledger, as an overwritten object would."""
    [key] = [key for key in objects.objects if key.startswith(f"source={source_id}/")]
    stored = objects.objects[key]
    objects.objects[key] = type(stored)(stored.body + b"\0", stored.metadata)


def test_nothing_is_imported_and_no_client_is_built_unless_importing_is_enabled(
    sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "")
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: pytest.fail("built a client"))

    assert import_at_run_start(sqlite_engine, reads=READS, full_comparison_day=TODAY) is None
    assert {r.status for r in read_import_records(sqlite_engine).values()} == {None}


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


def test_an_inconsistent_source_is_not_tried_again(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    _import(sqlite_engine, objects)
    _change_an_object(objects, OBSERVATIONS)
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


def test_a_full_comparison_that_did_not_pass_is_repeated_the_same_day(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    [first, *_] = one_object_of_every_source()
    objects.failing_reads.add(first.key)
    _import(sqlite_engine, objects)
    objects.failing_reads.clear()

    _import(sqlite_engine, objects, now=NOW + timedelta(hours=1))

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

    assert imported is not None
    [attempt] = imported.attempts
    assert attempt.outcome is AttemptOutcome.FAILED
    assert [u.failure for u in imported.unverified()] == [ImportFailure.IMPORT_FAILED] * 2
    assert "DATA_AWS_ACCESS_KEY_ID" in imported.unverified()[0].detail


def test_an_import_that_cannot_keep_its_objects_is_a_failure_not_an_exception(
    sqlite_engine: Engine, objects: FakeObjects
) -> None:
    def disk_full(listed: object) -> None:
        raise MirrorWriteError("cannot keep the object in the mirror")

    objects.before_read = disk_full

    imported = _import(sqlite_engine, objects)

    assert [a.outcome for a in imported.attempts] == [AttemptOutcome.FAILED]
    assert {u.failure for u in imported.unverified()} == {ImportFailure.IMPORT_FAILED}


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
