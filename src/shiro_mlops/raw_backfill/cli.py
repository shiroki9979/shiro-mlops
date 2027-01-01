"""The backfill command. Exit codes: 0 when done with nothing wrong, 1 when not, 2 for a wrong call."""

import argparse
import logging
import sys
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from shiro_mlops.core.database import get_timescale_engine
from shiro_mlops.raw_backfill.audit import Audit, audit_rows
from shiro_mlops.raw_backfill.rebuild import AuditItem, Problem, reading
from shiro_mlops.raw_backfill.targets import (
    Target,
    TargetError,
    directory_target,
    operator_s3_client,
    s3_target,
)
from shiro_mlops.raw_backfill.upload import (
    AuditNotPassedError,
    ConflictingObjectsError,
    Selection,
    select,
    upload,
)

CLI_DESCRIPTION = (
    "Rebuild the raw responses the database kept as the objects cloud fetching writes, and upload "
    "them (ADR-0021). The database is only read."
)
_ROWS_SHOWN = 10


def main(argv: Sequence[str] | None = None) -> int:
    """Audit the rows, preview the objects or upload them."""
    parser = _parser()
    options = parser.parse_args(argv)
    engine = _engine(parser, options.database)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        target = _target(options) if options.action == "upload" else None
        with reading(engine) as conn:
            if target is not None:
                return _upload(conn, target, options)
            return _report(conn, options)
    except TargetError as error:
        print(f"{error}. Objects already written stay; run again to go on.", file=sys.stderr)
        return 1
    except SQLAlchemyError as error:
        print(f"cannot read the database: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()


def _report(conn: Connection, options: argparse.Namespace) -> int:
    """The audit, or the preview of an upload; neither writes anything."""
    audit = audit_rows(conn)
    if options.action == "audit":
        _print_audit(audit, all_rows=options.all_rows)
    else:
        _print_selection(audit, _selection(audit, options))
        _print_problems(audit, all_rows=options.all_rows)
    return 0 if audit.passed else 1


def _upload(conn: Connection, target: Target, options: argparse.Namespace) -> int:
    try:
        report = upload(
            conn, target, include_refetched_forecasts=options.include_refetched_forecasts
        )
    except AuditNotPassedError as error:
        _print_problems(error.audit, all_rows=options.all_rows)
        print(f"Not uploaded: {error}.", file=sys.stderr)
        return 1
    except ConflictingObjectsError as error:
        print(f"Stopped: {error}, which was left as it is:", file=sys.stderr)
        for key in error.keys:
            print(f"  {key}", file=sys.stderr)
        return 1
    print(f"written {report.written}, skipped {report.skipped}, left out {report.excluded}")
    return 0


def _engine(parser: argparse.ArgumentParser, uri: str | None) -> Engine:
    if uri == "":
        parser.error("--database is empty")
    try:
        return get_timescale_engine(uri)
    # WHY-NOT(ValueError): with an unescaped "@" and ":" in the password SQLAlchemy takes part of it
    # for the port. Neither error's message is printed; both may quote the password.
    except (ArgumentError, ValueError):
        parser.error("--database is not a database URI")


def _target(options: argparse.Namespace) -> Target:
    if options.output_dir is not None:
        return directory_target(Path(options.output_dir))
    return s3_target(operator_s3_client(), options.bucket)


def _selection(audit: Audit, options: argparse.Namespace) -> Selection:
    return select(audit, include_refetched_forecasts=options.include_refetched_forecasts)


def _print_audit(audit: Audit, *, all_rows: bool) -> None:
    problems = _by_check(audit)
    for source_id, objects in audit.object_counts.items():
        print(f"{source_id}: {objects} objects")
        for (checked, item), count in audit.counts.items():
            if checked == source_id:
                print(f"  {item}: {count}")
                _print_rows(problems[source_id, item], all_rows=all_rows)


def _print_problems(audit: Audit, *, all_rows: bool) -> None:
    for (source_id, item), problems in _by_check(audit).items():
        print(f"{source_id} {item}: {len(problems)}")
        _print_rows(problems, all_rows=all_rows)


def _by_check(audit: Audit) -> dict[tuple[str, AuditItem], list[Problem]]:
    found: defaultdict[tuple[str, AuditItem], list[Problem]] = defaultdict(list)
    for problem in audit.problems:
        found[problem.source_id, problem.item].append(problem)
    return found


def _print_rows(problems: list[Problem], *, all_rows: bool) -> None:
    shown = problems if all_rows else problems[:_ROWS_SHOWN]
    for problem in shown:
        print(f"    {problem.row}" + (f": {problem.detail}" if problem.detail else ""))
    if len(shown) < len(problems):
        print(f"    and {len(problems) - len(shown)} more; --all-rows names them")


def _print_selection(audit: Audit, selection: Selection) -> None:
    for source_id in audit.object_counts:
        sizes = [obj.size for obj in selection.wanted if obj.source_id == source_id]
        left_out = sum(obj.source_id == source_id for obj in selection.excluded)
        line = f"{source_id}: {len(sizes)} objects, {sum(sizes)} bytes"
        print(f"{line}; {left_out} left out, still refetched" if left_out else line)
    total = sum(obj.size for obj in selection.wanted)
    print(f"total: {len(selection.wanted)} objects, {total} bytes")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shiro_mlops.raw_backfill", description=CLI_DESCRIPTION
    )
    source = argparse.ArgumentParser(add_help=False)
    source.add_argument(
        "--database",
        metavar="URI",
        help="SQLAlchemy URI of the source database (default: the configured TimescaleDB)",
    )
    source.add_argument(
        "--all-rows",
        action="store_true",
        help=f"name every row with a problem, not only the first {_ROWS_SHOWN} of each item",
    )
    chosen = argparse.ArgumentParser(add_help=False)
    chosen.add_argument(
        "--include-refetched-forecasts",
        action="store_true",
        help="include each dataset's forecast version fetched last; only once the host has "
        "stopped ingesting, which may still change it",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "audit",
        parents=[source],
        help="count the objects and everything that would stop an upload or the switch",
    )
    actions.add_parser(
        "preview",
        parents=[source, chosen],
        help="count the objects an upload would write, and their size; write nothing",
    )
    uploading = actions.add_parser(
        "upload", parents=[source, chosen], help="check everything, then write what is missing"
    )
    destination = uploading.add_mutually_exclusive_group(required=True)
    destination.add_argument(
        "--bucket",
        type=_not_empty,
        help="S3 bucket to write to, with the credentials and region boto3 finds by itself",
    )
    destination.add_argument(
        "--output-dir", type=_not_empty, metavar="DIR", help="local directory to write to"
    )
    return parser


def _not_empty(text: str) -> str:
    if not text:
        raise argparse.ArgumentTypeError("is empty; name the destination")
    return text
