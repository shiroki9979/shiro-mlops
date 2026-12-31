"""Resolve a Dagster run into its execution origin and as_of.

A schedule tags the run its tick launches with that tick, in Taiwan-local ISO
time, through ``tick_run_request``; assets never read the tick from config. Two
schedules are the exception, keying their runs with ``tick_run_key`` but deliberately
carrying no tick: the Forecast View export, whose as_of is always the run's creation
time, and the on-prem backup, which has no as_of. The
tick counts only in the run the scheduler daemon launched for it: one Dagster also
tagged with the schedule name and with a run key equal to the tick, and not a
re-execution, which copies the original run's tags. A run launched by hand from the
UI's tick preview carries the schedule name and the tick but no run key, so it has
no tick either.
Any other run has no tick, and each asset with an as_of declares what it does
then (``WithoutTick``): refuse, or fall back to now. Now is the run's creation
time, so every retry inside one run gets the same as_of. An asset may also
declare how long after its tick a run may start and still take the tick
(``max_start_delay``): a run that started later, after downtime or in a queue,
or that has no recorded start time, is refused rather than read data stored
after the tick as of it. Both times come from the run record, never the clock.
Flooring the as_of to a ten-minute slot or an hour stays with each asset's
domain functions.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import Enum, StrEnum
from zoneinfo import ZoneInfo

from dagster import (
    AssetExecutionContext,
    Failure,
    OpExecutionContext,
    RunRequest,
    ScheduleEvaluationContext,
)
from dagster_shared.check import CheckError

from shiro_mlops.core.datetime_utils import TAIWAN_TZ

SCHEDULED_TICK_TAG = "shiro_mlops/scheduled_tick"
SCHEDULE_NAME_TAG = "dagster/schedule_name"
RUN_KEY_TAG = "dagster/run_key"
REEXECUTION_TAGS = ("dagster/parent_run_id", "dagster/root_run_id")


class ExecutionOrigin(StrEnum):
    """Where a run came from; a retry inside a run keeps that run's origin."""

    SCHEDULED_TICK = "scheduled_tick"
    MANUAL = "manual"
    REEXECUTION = "reexecution"


class WithoutTick(Enum):
    """What an asset with an as_of does when its run carries no scheduled tick."""

    REFUSE = "refuse"
    FALL_BACK_TO_NOW = "fall_back_to_now"


class NoScheduledTickError(Exception):
    """The run has no scheduled tick, and the asset refuses to run without one."""

    def __init__(self, origin: ExecutionOrigin) -> None:
        self.origin = origin
        super().__init__(_REFUSAL_REASONS[origin])


_REFUSAL_REASONS = {
    ExecutionOrigin.MANUAL: (
        "This run has no scheduled tick: only the run a schedule tick launched carries one."
    ),
    ExecutionOrigin.REEXECUTION: (
        "This run is a re-execution: it copies the original run's tags, any scheduled tick "
        "among them, but runs later, so that tick is not its as_of."
    ),
}


class LateStartError(Exception):
    """The run cannot show it started within the asset's limit after its tick."""

    def __init__(
        self, tick: datetime, started_at: datetime | None, max_start_delay: timedelta
    ) -> None:
        self.tick = tick
        limit = f"{max_start_delay.total_seconds() / 60:g} minutes"
        if started_at is None:
            reason = (
                f"This run has no recorded start time, so it cannot show it started within "
                f"{limit} of its scheduled tick {tick.isoformat()}."
            )
        else:
            reason = (
                f"This run started at {started_at.isoformat(timespec='seconds')}, more than "
                f"{limit} after its scheduled tick {tick.isoformat()}: data stored since the "
                "tick would be read as of it."
            )
        super().__init__(
            f"{reason} Only a run started within {limit} of its tick may use the tick as its as_of."
        )


def resolve_as_of(
    tags: Mapping[str, str],
    created_at: datetime,
    *,
    without_tick: WithoutTick,
    started_at: datetime | None = None,
    max_start_delay: timedelta | None = None,
) -> datetime:
    """The run's as_of in naive Taiwan-local time, not yet floored to any slot.

    With ``max_start_delay``, the tick counts only if ``started_at`` shows the run
    started no later than that after it; otherwise ``LateStartError``.
    """
    origin = execution_origin(tags)
    if origin is ExecutionOrigin.SCHEDULED_TICK:
        tick = _to_taiwan_local(datetime.fromisoformat(tags[SCHEDULED_TICK_TAG]))
        if max_start_delay is not None:
            _require_start_within(tick, started_at, max_start_delay)
        return tick
    if without_tick is WithoutTick.REFUSE:
        raise NoScheduledTickError(origin)
    return _to_taiwan_local(created_at)


def _require_start_within(
    tick: datetime, started_at: datetime | None, max_start_delay: timedelta
) -> None:
    started = None if started_at is None else _to_taiwan_local(started_at)
    if started is None or started - tick > max_start_delay:
        raise LateStartError(tick, started, max_start_delay)


def execution_origin(tags: Mapping[str, str]) -> ExecutionOrigin:
    """A tick counts only in the run the scheduler daemon launched for that same tick."""
    if any(tag in tags for tag in REEXECUTION_TAGS):
        return ExecutionOrigin.REEXECUTION
    if SCHEDULE_NAME_TAG in tags and _daemon_launched_this_tick(tags):
        return ExecutionOrigin.SCHEDULED_TICK
    return ExecutionOrigin.MANUAL


def _daemon_launched_this_tick(tags: Mapping[str, str]) -> bool:
    tick = tags.get(SCHEDULED_TICK_TAG)
    # WHY-NOT(RUN_KEY_TAG): the schedule name alone does not prove a scheduled run. Evaluating
    # a tick already merges the schedule name and the tick into the request's tags, and the
    # UI's tick preview copies them onto a run someone launches by hand for any past or
    # future tick. Only the daemon adds the run key, which tick_run_request sets to the tick.
    return bool(tick) and tags.get(RUN_KEY_TAG) == tick


def run_as_of(
    context: AssetExecutionContext | OpExecutionContext,
    *,
    without_tick: WithoutTick,
    max_start_delay: timedelta | None = None,
) -> datetime:
    """The as_of of the run this asset or op executes in: its tags and run record, never the clock.

    A refusal fails the run with a ``Failure`` that says why the run has no tick. A run
    started too late after its tick raises ``LateStartError`` instead, carrying the tick,
    so the asset can fail naming the tick as it names its other outcomes.
    """
    record = context.instance.get_run_record_by_id(context.run_id)
    assert record is not None, "a run in progress has a run record"
    started_at = (
        None if record.start_time is None else datetime.fromtimestamp(record.start_time, UTC)
    )
    try:
        return resolve_as_of(
            context.run.tags,
            record.create_timestamp,
            without_tick=without_tick,
            started_at=started_at,
            max_start_delay=max_start_delay,
        )
    except NoScheduledTickError as refusal:
        raise Failure(description=str(refusal)) from refusal


def tick_run_request(context: ScheduleEvaluationContext) -> RunRequest:
    """Key and tag the run with the tick; an evaluation without a tick gets neither."""
    tick = tick_run_key(context)
    if tick is None:
        return RunRequest()
    return RunRequest(run_key=tick, tags={SCHEDULED_TICK_TAG: tick})


def tick_run_key(context: ScheduleEvaluationContext) -> str | None:
    """Deduplicate repeated evaluations of the same tick with a run key."""
    tick = scheduled_tick(context)
    if tick is None:
        return None
    return tick.isoformat(timespec="seconds")


def scheduled_tick(context: ScheduleEvaluationContext) -> datetime | None:
    """The tick in naive Taiwan-local time, or None for an evaluation built without one.

    Dagster raises CheckError on access instead of returning None when no tick was
    set, so a plain ``is None`` check never runs.
    """
    try:
        tick = context.scheduled_execution_time
    except CheckError:
        return None
    return _to_taiwan_local(tick)


def sensor_evaluation_time() -> datetime:
    """Now, in naive Taiwan-local time, for a sensor: a sensor evaluation has no tick."""
    return _to_taiwan_local(datetime.now(UTC))


def _to_taiwan_local(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(ZoneInfo(TAIWAN_TZ)).replace(tzinfo=None)
