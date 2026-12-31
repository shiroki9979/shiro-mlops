"""Derive hourly actual load from stored regional snapshots outside the schedule's reach.

The scheduled ``raw_taipower_load`` asset only reaches back ``HOURLY_LOAD_CATCHUP_MAX_HOURS``
after the latest derived hour, so snapshots stored before the derivation went live, or
before an outage longer than that limit, are never turned into hourly load. By default this
applies the same derivation to those stored snapshots and never overwrites a stored hour
(ADR-0008 Notes).

``--recompute-existing`` instead rewrites the load and knowledge time of the derived hours
already stored, adding none (ADR-0018 §2.1). Hours the stored snapshots cannot derive are
kept as they are and listed; running it again changes nothing.

Neither mode refetches from Taipower.

Usage (Asia/Taipei times):
    uv run python scripts/rederive_hourly_actual_load.py \
        --start 2026-09-06T00:00:00 --end 2026-11-10T00:00:00 --dry-run
    uv run python scripts/rederive_hourly_actual_load.py \
        --start 2026-09-06T00:00:00 --end 2026-12-31T00:00:00 --recompute-existing --dry-run
"""

from __future__ import annotations

import argparse
from datetime import datetime

from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.data.hourly_actual_load import HourWindow, floor_to_hour
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.repository import TimeSeriesRepository

CLI_DESCRIPTION = (
    "Derive hourly actual load from stored regional snapshots: the hours no row holds yet, "
    "or with --recompute-existing the derived hours already stored."
)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--start", required=True, type=datetime.fromisoformat)
    parser.add_argument("--end", required=True, type=datetime.fromisoformat)
    parser.add_argument("--min-samples", type=int, default=settings.HOURLY_LOAD_MIN_SAMPLES)
    parser.add_argument(
        "--recompute-existing",
        action="store_true",
        help="Rewrite stored derived hours from their snapshots instead of filling free hours.",
    )
    parser.add_argument("--dry-run", action="store_true", help="List the hours, write nothing.")
    return parser.parse_args(argv)


def _reject_partial_hours(start: datetime, end: datetime) -> None:
    """Both edges must be whole Taiwan-local hours, given without a UTC offset.

    An edge inside an hour would derive that hour from only the samples after it; the
    partial mean is then stored as the hour's load, and filling free hours later never
    overwrites it.
    """
    for option, moment in (("--start", start), ("--end", end)):
        if moment.tzinfo is not None:
            raise SystemExit(
                f"{option} {moment.isoformat()} must be Asia/Taipei time without a UTC offset."
            )
        if moment != floor_to_hour(moment):
            raise SystemExit(f"{option} {moment.isoformat()} must be a whole hour.")


def _reject_unfinished_window(start: datetime, end: datetime) -> None:
    latest_completed = floor_to_hour(taiwan_now().to_pydatetime().replace(tzinfo=None))
    if end > latest_completed:
        raise SystemExit(
            f"--end {end.isoformat()} is later than the latest completed hour "
            f"{latest_completed.isoformat()}; unfinished hours must not be derived."
        )
    if start >= end:
        raise SystemExit(f"--start {start.isoformat()} must be earlier than --end.")


def main(argv: list[str] | None = None, engine: Engine | None = None) -> int:
    args = _parse_args(argv)
    _reject_partial_hours(args.start, args.end)
    _reject_unfinished_window(args.start, args.end)
    store = TimeSeriesRepository(engine=engine).hourly_actual_load_store
    window = HourWindow(start=args.start, end=args.end)
    run = _recompute_existing if args.recompute_existing else _fill_free_hours
    outcome = run(store, window, min_samples=args.min_samples, dry_run=args.dry_run)
    print(f"{outcome} in [{args.start.isoformat()}, {args.end.isoformat()}).")
    return 0


def _fill_free_hours(
    store: HourlyActualLoadStore, window: HourWindow, *, min_samples: int, dry_run: bool
) -> str:
    hours = store.rederive(window, min_samples=min_samples, dry_run=dry_run)
    print(hours.to_string(index=False))
    return f"{'Would write' if dry_run else 'Wrote'} {len(hours)} hours"


def _recompute_existing(
    store: HourlyActualLoadStore, window: HourWindow, *, min_samples: int, dry_run: bool
) -> str:
    recomputation = store.recompute_stored(window, min_samples=min_samples, dry_run=dry_run)
    print(recomputation.recomputed.to_string(index=False))
    for hour in recomputation.kept_hours:
        print(f"Cannot be derived, kept as stored: {hour.isoformat()}")
    recompute, keep = ("Would recompute", "keep") if dry_run else ("Recomputed", "kept")
    return (
        f"{recompute} {len(recomputation.recomputed)} hours "
        f"and {keep} {len(recomputation.kept_hours)} hours"
    )


if __name__ == "__main__":
    raise SystemExit(main())
