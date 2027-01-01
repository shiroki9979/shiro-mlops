"""The comparison commands. Exit codes: 0 when nothing failed, 1 when something did or the
databases cannot be compared, 2 for a wrong call."""

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from shiro_mlops.core.database_argument import engine_of_argument, shown_database
from shiro_mlops.core.storage_time import to_storage_time
from shiro_mlops.ingestion_comparison.parallel_period import (
    ParallelReport,
    SourceCoverage,
    SourceTimeValues,
    check_parallel_period,
)
from shiro_mlops.ingestion_comparison.reading import (
    DEFAULT_KEYS_KEPT,
    ListedKeys,
    SchemaMigrationMismatchError,
    read_only,
    written_value,
)
from shiro_mlops.ingestion_comparison.tables import (
    ComparisonMode,
    TableComparison,
    TableReport,
    compare_ingestion_tables,
)

CLI_DESCRIPTION = (
    "Compare the ingestion tables of two databases (ADR-0021). Both are only read, and both must "
    "be named: the configured database is never assumed."
)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one check and print what it found."""
    parser = _parser()
    options = parser.parse_args(argv)
    if options.check == "parallel" and options.end <= options.start:
        parser.error("--end must be later than --start")
    baseline = _existing_database(parser, "--baseline", options.baseline)
    candidate = _existing_database(parser, "--candidate", options.candidate)
    if _location(baseline) == _location(candidate):
        parser.error("--baseline and --candidate are the same database")
    print(f"Baseline: {shown_database(baseline)}\nCandidate: {shown_database(candidate)}")
    try:
        return _check(baseline, candidate, options)
    finally:
        baseline.dispose()
        candidate.dispose()


def _check(baseline: Engine, candidate: Engine, options: argparse.Namespace) -> int:
    for side, engine in (("baseline", baseline), ("candidate", candidate)):
        if (unreadable := _unreadable(engine)) is not None:
            print(f"Cannot read the {side}: {unreadable}", file=sys.stderr)
            return 1
    try:
        passed = bool(options.run(baseline, candidate, options))
    except SchemaMigrationMismatchError as error:
        print(error, file=sys.stderr)
        return 1
    print("PASSED" if passed else "FAILED")
    return 0 if passed else 1


def _unreadable(engine: Engine) -> str | None:
    """Why the database cannot be read: the error's kind alone, as its text can quote the URI."""
    try:
        with read_only(engine):
            return None
    except SQLAlchemyError as error:
        return type(error).__name__


def _existing_database(parser: argparse.ArgumentParser, option: str, uri: str) -> Engine:
    engine = engine_of_argument(parser, option, uri)
    file = engine.url.database
    # WHY-NOT(is_file): connecting would create a missing SQLite file, a write to what is compared.
    if engine.dialect.name == "sqlite" and not (file and Path(file).is_file()):
        parser.error(f"{option} names no existing SQLite file")
    return engine


def _location(engine: Engine) -> tuple[object, ...]:
    url = engine.url
    return url.get_backend_name(), url.host, url.port, url.database, url.query


def _compare_tables(baseline: Engine, candidate: Engine, options: argparse.Namespace) -> bool:
    print(f"Mode: {options.mode.value}")
    if options.before is not None:
        print(f"Range: before {written_value(options.before)}")
    report = compare_ingestion_tables(
        baseline,
        candidate,
        mode=options.mode,
        before=options.before,
        keys_kept=options.keys_shown,
    )
    _print_tables(report)
    if report.nothing_compared:
        print(
            "Nothing was compared: no data row of either database is in the range. "
            "Check --before and that both databases were filled.",
            file=sys.stderr,
        )
    return report.passed


def _check_parallel(baseline: Engine, candidate: Engine, options: argparse.Namespace) -> bool:
    print(f"Period: {written_value(options.start)} until {written_value(options.end)}")
    report = check_parallel_period(
        baseline, candidate, options.start, options.end, keys_kept=options.keys_shown
    )
    _print_parallel(report)
    if report.nothing_checked:
        print(
            "Nothing was checked: the baseline first stored nothing in the period. "
            "Check --start, --end and which database is the baseline.",
            file=sys.stderr,
        )
    return report.passed


def _print_tables(report: TableReport) -> None:
    for table in report.tables:
        print("\n".join(_table_lines(table)))


def _table_lines(table: TableComparison) -> list[str]:
    lines = [
        f"{table.table}: {_verdict(table)}",
        f"  baseline {table.baseline.rows} rows, sha256 {table.baseline.sha256}",
        f"  candidate {table.candidate.rows} rows, sha256 {table.candidate.sha256}",
    ]
    for problem, listed in table.problems.items():
        cut = f", the first {len(listed.keys)}:" if listed.count > len(listed.keys) else ""
        lines.append(f"  {problem.value}: {listed.count}{cut}")
        lines += [f"    {key}" for key in listed.keys]
    lines += [
        f"  expected: {difference.value}: {rows} rows"
        for difference, rows in table.conversions.items()
    ]
    return lines


def _verdict(table: TableComparison) -> str:
    if table.nothing_compared:
        return "NO ROWS COMPARED"
    return "same" if table.passed else "DIFFERENT"


def _print_parallel(report: ParallelReport) -> None:
    print("Coverage, by source:")
    for source in report.coverage:
        print("\n".join(_coverage_lines(source)))
    print("Values at the same source time, by table:")
    for table in report.values:
        print("\n".join(_value_lines(table)))


def _coverage_lines(source: SourceCoverage) -> list[str]:
    marked = "NOTHING CHECKED, " if source.nothing_checked else ""
    return [
        f"{source.source_id}: {marked}{source.checked} checked, {source.missing.count} missing, "
        f"{source.only_in_candidate} only in the candidate",
        *_key_lines(source.missing),
    ]


def _value_lines(table: SourceTimeValues) -> list[str]:
    marked = "NOTHING COMPARED, " if table.nothing_compared else ""
    return [
        f"{table.table}: {marked}{table.compared} compared, {table.different.count} different",
        *_key_lines(table.different),
    ]


def _key_lines(listed: ListedKeys) -> list[str]:
    unlisted = listed.count - len(listed.keys)
    return [f"  {key}" for key in listed.keys] + ([f"  and {unlisted} more"] if unlisted else [])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shiro_mlops.ingestion_comparison", description=CLI_DESCRIPTION
    )
    checks = parser.add_subparsers(dest="check", required=True)
    tables = _add_check(
        checks.add_parser("tables", help="compare the ingestion tables row by row"),
        _compare_tables,
    )
    tables.add_argument(
        "--mode",
        type=ComparisonMode,
        choices=list(ComparisonMode),
        default=ComparisonMode.STRICT,
        help="strict: the import wrote both databases, nothing may differ. cutover: the host's own "
        "ingestion wrote the baseline, whose expected differences are converted and counted "
        "(default: %(default)s)",
    )
    tables.add_argument(
        "--before",
        type=_taiwan_instant,
        metavar="TIME",
        help="compare only rows with an earlier created_at, and ledger rows with an earlier fetch "
        "time (ISO 8601; Taiwan time without an offset)",
    )
    parallel = _add_check(
        checks.add_parser(
            "parallel", help="check that the cloud has what the host ingested in a period"
        ),
        _check_parallel,
    )
    for option, described in (("--start", "first instant"), ("--end", "instant after the last")):
        parallel.add_argument(
            option,
            type=_taiwan_instant,
            required=True,
            metavar="TIME",
            help=f"{described} of the period, by the baseline's created_at (ISO 8601; Taiwan time "
            "without an offset)",
        )
    return parser


def _add_check(
    parser: argparse.ArgumentParser,
    run: Callable[[Engine, Engine, argparse.Namespace], bool],
) -> argparse.ArgumentParser:
    parser.set_defaults(run=run)
    parser.add_argument(
        "--baseline", required=True, metavar="URI", help="SQLAlchemy URI of the trusted database"
    )
    parser.add_argument(
        "--candidate", required=True, metavar="URI", help="SQLAlchemy URI of the database to check"
    )
    parser.add_argument(
        "--keys-shown",
        type=_count,
        metavar="N",
        default=DEFAULT_KEYS_KEPT,
        help="list at most this many keys of each problem; all are counted (default: %(default)s)",
    )
    return parser


def _taiwan_instant(value: str) -> datetime:
    return to_storage_time(datetime.fromisoformat(value))


def _count(value: str) -> int:
    count = int(value)
    if count < 0:
        raise argparse.ArgumentTypeError(f"{value} is negative")
    return count
