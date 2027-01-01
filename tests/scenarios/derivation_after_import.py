"""The hourly load derivation where this stack imports (#594), shared across database dialects.

Each scenario runs the deployed asset at schedule ticks. ``Host.elsewhere`` is another
operation's import. A sample is one regional response; four in an hour make it valid.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from dagster import DagsterInstance, materialize
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.pipelines.assets import raw_taipower_load
from shiro_mlops.pipelines.schedules import hourly_actual_load_schedule
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.ingestion_tables import clear_ingestion_tables
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.helpers import derived_load_series, scheduled_run_tags
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    LOCATIONS,
    REGIONS,
    UNITS,
    one_object_of_every_source,
    regions,
)
from tests.run_start_imports import NOT_VERIFIED, ImportingStack, enable_importing, states

TAIPEI = ZoneInfo("Asia/Taipei")
DAY = datetime(2026, 12, 20)
MINUTES = (5, 15, 25, 35)
"""When an hour's four samples are fetched; each is measured at the same minute."""


def _utc(local: datetime) -> datetime:
    return local.replace(tzinfo=TAIPEI).astimezone(UTC)


def sample(
    fetched: datetime, load: float = 800.0, *, measured: datetime | None = None
) -> RawResponseObject:
    """All four regions at ``load`` 萬瓩 each: 800 makes 32,000 MW."""
    return regions(
        _utc(fetched),
        dict.fromkeys(("北部", "中部", "南部", "東部"), str(load)),
        measured=None if measured is None else _utc(measured),
    )


def hour_of(start: datetime, load: float = 800.0) -> list[RawResponseObject]:
    return [sample(start + timedelta(minutes=minute), load) for minute in MINUTES]


@dataclass
class Host:
    """A stack that imports: its database, its Dagster instance and the objects in S3."""

    engine: Engine
    instance: DagsterInstance
    s3: ImportingStack

    def elsewhere(self, **options: Any) -> None:
        """Another operation imports everything there is."""
        import_raw_responses(
            self.engine, self.s3.objects, locations=LOCATIONS, full_comparison=True, **options
        )

    def derive(self, tick: datetime) -> dict[str, Any]:
        """Run the asset as the schedule would at ``tick``; its metadata, empty if it failed."""
        result = materialize(
            [raw_taipower_load],
            resources={"time_series_repo": TimeSeriesRepository(self.engine, auto_init=False)},
            tags=scheduled_run_tags(hourly_actual_load_schedule, tick.replace(tzinfo=TAIPEI)),
            instance=self.instance,
            raise_on_error=False,
        )
        if not result.success:
            return {}
        [event] = result.asset_materializations_for_node("raw_taipower_load")
        return {key: value.value for key, value in event.metadata.items()}

    def warnings(self) -> list[str]:
        """Every warning the asset logged so far."""
        return [
            entry.user_message
            for run in self.instance.get_run_records()
            for entry in self.instance.all_logs(run.dagster_run.run_id)
            if entry.dagster_event is None and entry.level == 30
        ]

    def load(self) -> dict[datetime, float]:
        stored = derived_load_series(self.engine)
        hours = (hour.to_pydatetime() for hour in stored["datetime"])
        return dict(zip(hours, stored["load_mw"], strict=True))


def _window(start: datetime, hours: int = 1) -> dict[str, str]:
    return {"start": start.isoformat(), "end": (start + timedelta(hours=hours)).isoformat()}


def hours_another_operation_imported_are_derived_next(host: Host) -> None:
    """The derivation's own import finds nothing new, and the hours are ten days old."""
    host.s3.objects.add(*hour_of(DAY + timedelta(hours=23)))
    host.derive(DAY + timedelta(days=1, minutes=5))
    old = [DAY - timedelta(days=10), DAY - timedelta(days=10, hours=-1), DAY - timedelta(days=9)]
    host.s3.objects.add(*(item for hour in old for item in hour_of(hour)))
    host.elsewhere()
    reads = len(host.s3.objects.reads)

    metadata = host.derive(DAY + timedelta(days=1, hours=1, minutes=5))

    assert len(host.s3.objects.reads) == reads
    assert host.load() == dict.fromkeys([*old, DAY + timedelta(hours=23)], 32000.0)
    # 各時段的前一小時也重算：它的樣本可能被同一時段較晚的回應取代。
    assert metadata["imported_windows"] == [
        _window(old[0] - timedelta(hours=1), 3),
        _window(old[2] - timedelta(hours=1), 2),
    ]


def an_outage_longer_than_the_catch_up_limit_is_recovered_once(host: Host) -> None:
    """Twelve days without importing; the 168-hour window alone would leave the first five out."""
    host.s3.objects.add(*hour_of(DAY))
    host.derive(DAY + timedelta(hours=1, minutes=5))
    missed = [DAY + timedelta(hours=step) for step in range(1, 12 * 24)]
    host.s3.objects.add(*(item for hour in missed for item in hour_of(hour)))
    back = DAY + timedelta(days=12, minutes=5)

    metadata = host.derive(back)

    assert host.load() == dict.fromkeys([DAY, *missed], 32000.0)
    assert host.warnings() == []
    window_start = back.replace(minute=0) - timedelta(hours=168)
    assert metadata["imported_windows"] == [
        {"start": DAY.isoformat(), "end": window_start.isoformat()}
    ]
    assert host.derive(back + timedelta(hours=1))["imported_windows"] == []


def hours_the_import_does_not_reach_are_still_warned_about(host: Host) -> None:
    """The cloud fetched nothing for a while either: hours without any object stay a gap."""
    host.s3.objects.add(*hour_of(DAY))
    host.derive(DAY + timedelta(hours=1, minutes=5))
    host.s3.objects.add(*hour_of(DAY + timedelta(days=2)))

    host.derive(DAY + timedelta(days=12, minutes=5))

    assert host.load() == dict.fromkeys([DAY, DAY + timedelta(days=2)], 32000.0)
    [warning] = host.warnings()
    assert "[2026-12-20T01:00:00, 2026-12-25T00:00:00)" in warning


def a_late_sample_changes_an_hour_older_than_the_window(host: Host) -> None:
    host.s3.objects.add(*hour_of(DAY))
    host.derive(DAY + timedelta(hours=1, minutes=5))
    host.derive(DAY + timedelta(hours=30, minutes=5))
    host.s3.objects.add(sample(DAY + timedelta(minutes=45), 900.0))
    host.elsewhere()

    host.derive(DAY + timedelta(hours=31, minutes=5))

    assert host.load() == {DAY: pytest.approx((4 * 32000.0 + 36000.0) / 5)}


def a_sample_measured_well_before_its_fetch_counts_for_the_hour_it_was_measured_in(
    host: Host,
) -> None:
    """The source served 09:35 until 12:05; the ledger only knows the 12:00 slot."""
    morning = DAY + timedelta(hours=9)
    host.s3.objects.add(*hour_of(morning)[:3])
    host.derive(morning + timedelta(hours=1, minutes=5))
    assert host.load() == {}
    host.s3.objects.add(
        sample(morning + timedelta(hours=3, minutes=5), measured=morning + timedelta(minutes=35))
    )
    host.elsewhere()

    host.derive(DAY + timedelta(days=9, minutes=5))

    assert host.load() == {morning: 32000.0}


def objects_parsed_again_count_as_imported(host: Host) -> None:
    host.s3.objects.add(*hour_of(DAY))
    broken = replace(SOURCE_IMPORTS[REGIONS], parse=_cannot_parse)
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(SOURCE_IMPORTS, REGIONS, broken)
        host.derive(DAY + timedelta(hours=1, minutes=5))
    host.derive(DAY + timedelta(days=2, minutes=5))
    assert host.load() == {}

    host.elsewhere(reparse=True)
    host.derive(DAY + timedelta(days=2, hours=1, minutes=5))

    assert host.load() == {DAY: 32000.0}


def _cannot_parse(*_: object) -> Any:
    raise ValueError("a column was renamed")


def a_failed_derivation_leaves_its_hours_to_the_next(host: Host) -> None:
    host.s3.objects.add(*hour_of(DAY))
    host.elsewhere()

    def unreachable(*_: object) -> int:
        raise ConnectionError("database briefly unreachable")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(HourlyActualLoadStore, "write", unreachable)
        assert host.derive(DAY + timedelta(days=9, minutes=5)) == {}

    host.derive(DAY + timedelta(days=9, hours=1, minutes=5))

    assert host.load() == {DAY: 32000.0}


def a_run_long_after_its_tick_leaves_the_later_hours_to_the_next(host: Host) -> None:
    """Queued for days: its import finds objects of hours its tick does not cover."""
    later = DAY + timedelta(days=1)
    host.s3.objects.add(*hour_of(DAY), *hour_of(later))
    host.elsewhere(objects_per_transaction=4)

    host.derive(DAY + timedelta(hours=1, minutes=5))
    assert host.load() == {DAY: 32000.0}
    host.derive(DAY + timedelta(days=12, minutes=5))

    assert host.load() == dict.fromkeys([DAY, later], 32000.0)


def a_tick_run_again_leaves_a_sample_of_its_open_hour_to_the_next(host: Host) -> None:
    """02:05 run again days later: 02:00 was still open then, and no later window reaches it."""
    hour = DAY + timedelta(hours=2)
    host.s3.objects.add(*hour_of(hour))
    host.derive(DAY + timedelta(days=9, minutes=5))
    host.s3.objects.add(sample(hour + timedelta(minutes=45), 900.0))
    host.elsewhere()

    host.derive(hour + timedelta(minutes=5))
    host.derive(DAY + timedelta(days=9, hours=1, minutes=5))

    assert host.load() == {hour: pytest.approx((4 * 32000.0 + 36000.0) / 5)}


def a_run_on_time_derives_a_late_sample_at_once_and_only_once(host: Host) -> None:
    """The same import brought an object of the hour still running, as every run on time finds."""
    host.s3.objects.add(*hour_of(DAY))
    host.elsewhere(clock=lambda: DAY + timedelta(days=2))
    host.derive(DAY + timedelta(days=2, minutes=5))
    now = DAY + timedelta(days=2, hours=1)
    host.s3.objects.add(sample(DAY + timedelta(minutes=45), 900.0), sample(now))
    host.elsewhere(clock=lambda: now + timedelta(minutes=4))

    metadata = host.derive(now + timedelta(minutes=5))

    assert host.load() == {DAY: pytest.approx((4 * 32000.0 + 36000.0) / 5)}
    assert metadata["imported_windows"] == [_window(DAY - timedelta(hours=1), 2)]
    assert host.derive(now + timedelta(hours=1, minutes=5))["imported_windows"] == []


def a_rebuild_has_every_hour_derived_again(host: Host) -> None:
    host.s3.objects.add(*hour_of(DAY, 700.0))
    host.derive(DAY + timedelta(hours=1, minutes=5))
    host.s3.objects.objects.clear()
    host.s3.objects.add(*hour_of(DAY, 800.0))
    host.elsewhere(rebuild=True)

    host.derive(DAY + timedelta(days=12, minutes=5))

    assert host.load() == {DAY: 32000.0}


def the_full_comparison_is_the_one_of_the_ticks_day(host: Host) -> None:
    host.derive(DAY + timedelta(hours=1, minutes=5))

    assert host.s3.calls[-1]["full_comparison_day"] == DAY.date()


def _a_source_it_does_not_read_changes_nothing(how: str) -> Callable[[Host], None]:
    def scenario(host: Host) -> None:
        host.s3.objects.add(*one_object_of_every_source(), *hour_of(DAY))
        for source_id in (FORECAST_089, FORECAST_091, UNITS):
            host.s3.fail(host.engine, source_id, how)

        metadata = host.derive(DAY + timedelta(hours=1, minutes=5))

        assert host.load() == {DAY: 32000.0}
        assert host.s3.waiting.waits == []
        assert metadata["raw_import_result"] == "verified"
        assert [states(metadata)[source] for source in (FORECAST_089, FORECAST_091, UNITS)] == [
            how
        ] * 3

    return scenario


def _an_unverified_import_derives_from_what_is_stored(how: str) -> Callable[[Host], None]:
    def scenario(host: Host) -> None:
        host.s3.objects.add(*hour_of(DAY), sample(DAY + timedelta(hours=1, minutes=5)))
        host.elsewhere()
        host.s3.fail(host.engine, REGIONS, how)

        metadata = host.derive(DAY + timedelta(hours=2, minutes=5))

        assert host.load() == {DAY: 32000.0}, "01:00 has one sample and stays empty"
        assert states(metadata)[REGIONS] == how
        assert metadata["raw_import_result"].startswith(f"{REGIONS}: {how} (")
        assert host.s3.waiting.waits == ([10, 20, 40] if how == "unreachable" else [])

    return scenario


SCENARIOS: dict[str, Callable[[Host], None]] = (
    {
        scenario.__name__: scenario
        for scenario in (
            hours_another_operation_imported_are_derived_next,
            an_outage_longer_than_the_catch_up_limit_is_recovered_once,
            hours_the_import_does_not_reach_are_still_warned_about,
            a_late_sample_changes_an_hour_older_than_the_window,
            a_sample_measured_well_before_its_fetch_counts_for_the_hour_it_was_measured_in,
            objects_parsed_again_count_as_imported,
            a_failed_derivation_leaves_its_hours_to_the_next,
            a_run_long_after_its_tick_leaves_the_later_hours_to_the_next,
            a_tick_run_again_leaves_a_sample_of_its_open_hour_to_the_next,
            a_run_on_time_derives_a_late_sample_at_once_and_only_once,
            a_rebuild_has_every_hour_derived_again,
            the_full_comparison_is_the_one_of_the_ticks_day,
        )
    }
    | {
        f"an_{how}_source_it_does_not_read_changes_nothing": (
            _a_source_it_does_not_read_changes_nothing(how)
        )
        for how in NOT_VERIFIED
    }
    | {
        f"an_{how}_source_derives_from_what_is_stored": (
            _an_unverified_import_derives_from_what_is_stored(how)
        )
        for how in NOT_VERIFIED
    }
)


def run_scenario(name: str, engine: Engine, instance: DagsterInstance) -> None:
    """Run one scenario on an empty database of its own."""
    ensure_timescale_hypertables(engine)
    with engine.begin() as connection:
        clear_ingestion_tables(connection)
    with pytest.MonkeyPatch.context() as patch:
        SCENARIOS[name](Host(engine, instance, enable_importing(patch)))
