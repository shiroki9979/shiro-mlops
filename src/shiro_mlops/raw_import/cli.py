"""The import command. Exit codes: 0 when every source is verified, 1 when not, 2 for a wrong call."""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from shiro_mlops.core.config import settings
from shiro_mlops.core.data_layer_s3 import MissingDataLayerKeyError
from shiro_mlops.core.database import get_timescale_engine
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.raw_import.importer import (
    DEFAULT_LOOK_BACK,
    ImportReport,
    RebuildRefusedError,
    SourceReport,
    import_raw_responses,
)
from shiro_mlops.raw_import.ingestion_tables import INGESTION_TABLES
from shiro_mlops.raw_import.s3 import object_source_from_settings
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    LastImport,
    failure_reason,
    keep_last_import,
)
from shiro_mlops.raw_responses.sources import load_sources

CLI_DESCRIPTION = (
    "Import raw responses into the ingestion tables and verify every source (ADR-0021). Reads "
    "the bucket RAW_RESPONSES_S3_BUCKET names, or the local directory when it is empty."
)
_UNLISTED_KEYS_SHOWN = 10


def main(argv: Sequence[str] | None = None) -> int:
    """Import once and print each source's state and what was imported."""
    parser = _parser()
    options = parser.parse_args(argv)
    if options.database == "":
        parser.error("--database is empty")
    try:
        engine = get_timescale_engine(options.database)
    # WHY-NOT(ValueError): with an unescaped "@" and ":" in the password SQLAlchemy takes part of it
    # for the port. Neither error's message is printed; both may quote the password.
    except (ArgumentError, ValueError):
        parser.error("--database is not a database URI")
    if _holds_part_of_the_password(engine.url):
        parser.error('--database is not a database URI: write an "@" in the password as %40')
    if options.rebuild:
        _print_rebuild_target(engine)
        if not options.confirm_rebuild:
            print("Nothing was emptied. Add --confirm-rebuild to empty these tables and import.")
            return 1
    try:
        report = _import_and_keep_outcome(engine, options)
    except (MissingDataLayerKeyError, RebuildRefusedError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    _print_report(report)
    return 0 if report.all_verified else 1


def _import_and_keep_outcome(engine: Engine, options: argparse.Namespace) -> ImportReport:
    """Import once and keep how it ended; one that never ran, refused or without the lock, is not."""
    try:
        report = _import(engine, options)
    except (MissingDataLayerKeyError, SQLAlchemyError) as error:
        failed = LastImport(AttemptOutcome.FAILED, taiwan_now(), failure_reason(error))
        keep_last_import(engine, failed)
        raise
    if report.lock_acquired:
        keep_last_import(engine, LastImport(AttemptOutcome.COMPLETED, taiwan_now(), None))
    return report


def _import(engine: Engine, options: argparse.Namespace) -> ImportReport:
    return import_raw_responses(
        engine,
        object_source_from_settings(
            settings, directory=options.mirror_dir, offline=options.offline
        ),
        locations=settings.cwa_locations,
        priority=options.priority,
        full_comparison=options.full_comparison,
        reparse=options.reparse,
        rebuild=options.rebuild,
        look_back=timedelta(hours=options.look_back_hours),
        time_limit=(
            None
            if options.time_limit_seconds is None
            else timedelta(seconds=options.time_limit_seconds)
        ),
    )


def _holds_part_of_the_password(url: URL) -> bool:
    """Whether an unescaped "@" in the password put the rest of it into the host or the database."""
    return url.password is not None and "@" in f"{url.host}{url.database}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shiro_mlops.raw_import", description=CLI_DESCRIPTION
    )
    parser.add_argument(
        "--database",
        metavar="URI",
        help="SQLAlchemy URI of the target database (default: the configured TimescaleDB)",
    )
    parser.add_argument(
        "--full-comparison",
        action="store_true",
        help="list every object, not only the recent ones, so late objects are found",
    )
    again = parser.add_mutually_exclusive_group()
    again.add_argument(
        "--reparse",
        action="store_true",
        help="also parse again the objects recorded as unparseable",
    )
    again.add_argument(
        "--rebuild",
        action="store_true",
        help="empty the ingestion tables, then import from nothing; needs --confirm-rebuild",
    )
    parser.add_argument(
        "--confirm-rebuild",
        action="store_true",
        help="confirm emptying the tables --rebuild names",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="read the local mirror alone; every source is left unreachable",
    )
    parser.add_argument(
        "--look-back-hours",
        type=_positive_number,
        metavar="HOURS",
        default=DEFAULT_LOOK_BACK / timedelta(hours=1),
        help="how far before the last imported object to list again (default: %(default)g)",
    )
    parser.add_argument(
        "--time-limit-seconds",
        type=_positive_number,
        metavar="SECONDS",
        help="stop after this long, waiting for the lock included (default: no limit)",
    )
    parser.add_argument(
        "--mirror-dir",
        type=Path,
        metavar="DIR",
        help="where the local objects are (default: DATA_DIR/raw-responses)",
    )
    parser.add_argument(
        "--priority",
        action="append",
        default=[],
        choices=list(load_sources()),
        metavar="SOURCE",
        help="import this source first; repeat for more, in order. One of: %(choices)s",
    )
    return parser


def _positive_number(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"{text} is not a positive number")
    return value


def _print_rebuild_target(engine: Engine) -> None:
    target = engine.url.set(query={}).render_as_string(hide_password=True)
    print(f"Target database: {target}")
    print("Tables to empty:")
    for table in INGESTION_TABLES:
        print(f"  {table}")


def _print_report(report: ImportReport) -> None:
    if not report.lock_acquired:
        print("Lock not acquired: another import is running. Nothing was imported.")
        return
    for source in report.sources:
        for line in _source_lines(source):
            print(line)
    if report.stopped_by_time_limit:
        print("Stopped by the time limit; what was committed stays. Import again to go on.")


def _source_lines(report: SourceReport) -> list[str]:
    status = report.status
    lines = [
        f"{report.source_id}: {status.state.value}",
        f"  imported {report.newly_imported}, unparseable {report.unparseable} "
        f"(ledger total {status.unparseable_count}), with warnings {report.with_warnings}; "
        f"{'full' if report.full_comparison else 'incremental'} listing",
    ]
    if report.coverage is not None:
        covered = report.coverage
        lines.append(f"  fetched {_span(covered.first_fetched_at, covered.last_fetched_at)}")
        if covered.first_slot is not None and covered.last_slot is not None:
            lines.append(f"  slots {_span(covered.first_slot, covered.last_slot)}")
    if status.last_verified_at is not None:
        lines.append(f"  last verified {_instant(status.last_verified_at)}")
    if status.last_error is not None:
        error = status.last_error
        lines.append(f"  last error {_instant(error.at)} {error.kind.value}: {error.message}")
    if report.unlisted_keys:
        lines.append(f"  in the ledger but not listed: {len(report.unlisted_keys)}")
        lines += [f"    {key}" for key in report.unlisted_keys[:_UNLISTED_KEYS_SHOWN]]
    return lines


def _span(first: datetime, last: datetime) -> str:
    return f"{_instant(first)} to {_instant(last)}"


def _instant(moment: datetime) -> str:
    """A Taiwan-local instant with its offset spelled out."""
    return f"{moment.isoformat(sep=' ', timespec='seconds')}+08:00"
