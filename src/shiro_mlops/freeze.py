"""Data freeze (凍結資料, ADR-0018 §2.2–§2.3): a read-only, same-schema SQLite slice of the store.

A freeze holds the rows of ``FROZEN_TABLES`` first written at or before the freeze instant,
read in one consistent transaction. Research reads it only through ``open_freeze``, which
returns the runtime the runner reads, so research and serving share one set of queries.

On a stack that imports raw responses the command imports first, and refuses to freeze while a
source the freeze reads is not verified (ADR-0021 §2.5).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

from shiro_mlops.core.config import settings
from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.core.schema_migrations import MIGRATIONS, SCHEMA_MIGRATION_TABLE
from shiro_mlops.core.storage_time import to_storage_time
from shiro_mlops.data.repository import TimeSeriesRepository
from shiro_mlops.data.taipower_regional_supply_demand_repository import (
    TaipowerRegionalSupplyDemandRepository,
)
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.raw_import.run_start import UnverifiedSource, import_at_run_start
from shiro_mlops.raw_import.status import STATUS_TABLE, read_import_records
from shiro_mlops.tasks.definition import HOURLY_ACTUAL_LOAD_TARGET
from shiro_mlops.tasks.ingested_sources import sources_of_inputs
from shiro_mlops.tasks.input_catalog import WeatherInput
from shiro_mlops.tasks.runner import TaskRuntime

FROZEN_TABLES = (
    "raw_taipower_load",
    "raw_taipower_regional_supply_demand_snapshot",
    "raw_cwa_station_observation",
    "raw_cwa_forecast_release",
    "raw_cwa_township_forecast",
    "issued_forecast",
    "issued_forecast_step",
    SCHEMA_MIGRATION_TABLE,
)
"""ADR-0018 §2.2: the tables that can be an ML task's target, input or comparison."""

FROZEN_SOURCES = sources_of_inputs(HOURLY_ACTUAL_LOAD_TARGET, WeatherInput.FORECAST)
"""The raw-response sources behind ``FROZEN_TABLES``: every input a task can read."""

ALLOW_UNVERIFIED_FLAG = "--allow-unverified"

PAYLOAD_KEPT_TABLES = frozenset({"raw_taipower_regional_supply_demand_snapshot"})
"""Tables whose ``raw_payload`` the freeze keeps; every other frozen table holds it as NULL."""

FREEZES_SUBDIR = Path("lab") / "freezes"
"""Where freezes live under the host's ``DATA_DIR``, the main checkout's, never a linked worktree's."""

CLI_DESCRIPTION = (
    "Freeze the data research reads (ADR-0018) into the main checkout's DATA_DIR/lab/freezes/. "
    "The freeze instant is now. Where raw responses are imported, imports them first and refuses "
    "to freeze while a source the freeze reads is not verified."
)

PAYLOAD_COLUMN = "raw_payload"
KNOWLEDGE_TIME_COLUMN = "created_at"
_COPY_BATCH_ROWS = 10_000


class FreezeChecksumError(ValueError):
    """A freeze file's SHA-256 differs from the one its manifest recorded."""


class FreezeSchemaError(RuntimeError):
    """The source records other schema migrations than this program, so its tables may differ.

    The freeze file takes this program's schema; run the freeze from a checkout whose
    migrations match the database's.
    """


class UnverifiedImportError(RuntimeError):
    """The import left a source the freeze reads unverified, so nothing was frozen."""

    def __init__(self, unverified: Sequence[UnverifiedSource]) -> None:
        sources = "\n".join(f"- {source}" for source in unverified)
        super().__init__(
            f"Not frozen: the import has not verified every source the freeze reads:\n{sources}\n"
            f"Freeze again once it has. {ALLOW_UNVERIFIED_FLAG} freezes the data already imported "
            "and marks the freeze as unverified; a model trained on it cannot be handed off."
        )


@dataclass(frozen=True)
class FreezeManifest:
    """What a freeze holds, written beside it as ``<freeze instant>.json``.

    ``frozen_at`` is Taiwan-local naive time; ``row_counts`` covers every frozen table;
    ``excluded_columns`` names the columns of frozen tables held as NULL. ``unverified_sources``
    maps each raw-response source the import had not verified to why; it is empty for a verified
    freeze, and the document then leaves it out, as every manifest did before it existed.
    """

    frozen_at: datetime
    git_revision: str
    schema_migrations: tuple[str, ...]
    row_counts: dict[str, int]
    sha256: str
    excluded_tables: tuple[str, ...]
    excluded_columns: dict[str, tuple[str, ...]]
    unverified_sources: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> str:
        document: dict[str, Any] = {
            "frozen_at": self.frozen_at.isoformat(),
            "git_revision": self.git_revision,
            "schema_migrations": list(self.schema_migrations),
            "row_counts": self.row_counts,
            "sha256": self.sha256,
            "excluded_tables": list(self.excluded_tables),
            "excluded_columns": {
                table: list(columns) for table, columns in self.excluded_columns.items()
            },
        }
        if self.unverified_sources:
            document["unverified_sources"] = self.unverified_sources
        return json.dumps(document, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, document: str) -> FreezeManifest:
        raw = json.loads(document)
        return cls(
            frozen_at=datetime.fromisoformat(raw["frozen_at"]),
            git_revision=raw["git_revision"],
            schema_migrations=tuple(raw["schema_migrations"]),
            row_counts={table: int(count) for table, count in raw["row_counts"].items()},
            sha256=raw["sha256"],
            excluded_tables=tuple(raw["excluded_tables"]),
            excluded_columns={
                table: tuple(columns) for table, columns in raw["excluded_columns"].items()
            },
            unverified_sources={
                source_id: str(state)
                for source_id, state in raw.get("unverified_sources", {}).items()
            },
        )


def manifest_path(freeze: Path) -> Path:
    """The manifest beside a freeze file: the same name with ``.json``."""
    return freeze.with_suffix(".json")


def read_freeze_manifest(freeze: Path) -> FreezeManifest:
    """Read the manifest written beside ``freeze``; does not verify the file against it."""
    return FreezeManifest.from_json(manifest_path(freeze).read_text(encoding="utf-8"))


def freeze_after_import(
    source: Engine,
    freezes_dir: Path,
    *,
    git_revision: str,
    mirror_directory: Path,
    allow_unverified: bool = False,
    clock: Callable[[], datetime] = taiwan_now,
) -> Path:
    """Import raw responses, then freeze with ``freeze_data``; only freeze where nothing imports.

    The freeze instant is taken after the import. With ``allow_unverified`` a freeze of
    unverified sources names them in its manifest.

    Raises
    ------
    UnverifiedImportError
        A source of ``FROZEN_SOURCES`` is not verified; no file is written.
    """
    unverified: Sequence[UnverifiedSource] = ()
    if settings.raw_import_enabled:
        with source.connect() as reading:
            # WHY-NOT(_require_this_programs_migrations): freeze_data checks again, but only after
            # the import, which would by then have written to tables of another schema.
            _require_this_programs_migrations(reading)
        imported = import_at_run_start(
            source,
            reads=FROZEN_SOURCES,
            full_comparison_day=clock().date(),
            mirror_directory=mirror_directory,
        )
        unverified = () if imported is None else imported.unverified()
    if unverified and not allow_unverified:
        raise UnverifiedImportError(unverified)
    return freeze_data(
        source,
        freezes_dir,
        git_revision=git_revision,
        clock=clock,
        unverified_sources={found.source_id: found.failure.value for found in unverified},
    )


def freeze_data(
    source: Engine,
    freezes_dir: Path,
    *,
    git_revision: str,
    clock: Callable[[], datetime] = taiwan_now,
    unverified_sources: Mapping[str, str] | None = None,
) -> Path:
    """Freeze ``source`` now into ``<freezes_dir>/<freeze instant>.sqlite`` and its manifest.

    The freeze instant is ``clock()`` to the second, taken just before the read transaction.
    Every frozen table keeps the rows whose ``created_at`` is at or before it, read in one
    transaction (``REPEATABLE READ READ ONLY`` on PostgreSQL). The file is written under a
    temporary name and hard-linked into place, so the target is never left half written.
    ``unverified_sources`` only marks the manifest; whether to freeze at all is the caller's.

    Raises
    ------
    FileExistsError
        A freeze of the same instant already exists; it is left unchanged.
    """
    frozen_at = _to_the_second(clock())
    target = freezes_dir / f"{frozen_at.isoformat()}.sqlite"
    if target.exists():
        raise FileExistsError(f"A freeze of {frozen_at.isoformat()} already exists: {target}")
    freezes_dir.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=freezes_dir, prefix=".freeze-", suffix=".partial")
    os.close(descriptor)
    temporary = Path(name)
    temporary_manifest = temporary.with_suffix(".json.partial")
    try:
        content = _write_freeze(source, temporary, frozen_at)
        manifest = FreezeManifest(
            frozen_at=frozen_at,
            git_revision=git_revision,
            schema_migrations=content.schema_migrations,
            row_counts=content.row_counts,
            sha256=_sha256(temporary),
            excluded_tables=content.excluded_tables,
            excluded_columns=content.excluded_columns,
            unverified_sources=dict(unverified_sources or {}),
        )
        temporary_manifest.write_text(manifest.to_json(), encoding="utf-8")
        os.link(temporary, target)
        os.link(temporary_manifest, manifest_path(target))
        return target
    finally:
        temporary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)


def open_freeze(freeze: Path) -> TaskRuntime:
    """The runtime over a freeze file, opened read-only after checking it against its manifest.

    Raises
    ------
    FreezeChecksumError
        The file's SHA-256 is not the one its manifest recorded.
    """
    return TaskRuntime.from_composition_root(_open_verified(freeze))


def open_freeze_regional_supply_demand(freeze: Path) -> TaipowerRegionalSupplyDemandRepository:
    """The regional supply-demand snapshots of a freeze, opened as ``open_freeze`` opens it.

    No ML task reads them, so they stay out of ``TaskRuntime``; research derives weather
    reference-point weights from them (lab.regional_weights).

    Raises
    ------
    FreezeChecksumError
        The file's SHA-256 is not the one its manifest recorded.
    """
    return _open_verified(freeze).regional_supply_demand_store


def _open_verified(freeze: Path) -> TimeSeriesRepository:
    expected = read_freeze_manifest(freeze).sha256
    actual = _sha256(freeze)
    if actual != expected:
        raise FreezeChecksumError(
            f"{freeze} has SHA-256 {actual}, but its manifest records {expected}"
        )
    engine = get_timescale_engine(uri=_read_only_uri(freeze))
    return TimeSeriesRepository(engine=engine, auto_init=False)


def _read_only_uri(freeze: Path) -> str:
    return f"sqlite:///file:{quote(str(freeze.resolve()))}?mode=ro&uri=true"


@dataclass(frozen=True)
class _FrozenContent:
    schema_migrations: tuple[str, ...]
    row_counts: dict[str, int]
    excluded_tables: tuple[str, ...]
    excluded_columns: dict[str, tuple[str, ...]]


def _write_freeze(source: Engine, target_file: Path, frozen_at: datetime) -> _FrozenContent:
    target = get_timescale_engine(uri=f"sqlite:///{target_file}")
    try:
        ensure_timescale_hypertables(target)
        with source.connect() as reading, target.begin() as writing:
            if reading.dialect.name != "sqlite":
                reading.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            _require_this_programs_migrations(reading)
            writing.execute(text(f"DELETE FROM {SCHEMA_MIGRATION_TABLE}"))
            row_counts = {
                table: _copy_table(reading, writing, table, frozen_at) for table in FROZEN_TABLES
            }
            return _FrozenContent(
                schema_migrations=tuple(
                    writing.execute(
                        text(f"SELECT id FROM {SCHEMA_MIGRATION_TABLE} ORDER BY id")
                    ).scalars()
                ),
                row_counts=row_counts,
                excluded_tables=tuple(
                    sorted(set(inspect(writing).get_table_names()) - set(FROZEN_TABLES))
                ),
                excluded_columns={
                    table: (PAYLOAD_COLUMN,) for table in _payload_dropped_tables(writing)
                },
            )
    finally:
        target.dispose()


def _require_this_programs_migrations(reading: Connection) -> None:
    recorded = set(reading.execute(text(f"SELECT id FROM {SCHEMA_MIGRATION_TABLE}")).scalars())
    known = {migration.id for migration in MIGRATIONS}
    if recorded != known:
        raise FreezeSchemaError(
            "The database and this program disagree on schema migrations; "
            f"only the database records: {sorted(recorded - known)}; "
            f"only this program knows: {sorted(known - recorded)}"
        )


def _to_the_second(instant: datetime) -> datetime:
    return datetime(
        instant.year, instant.month, instant.day, instant.hour, instant.minute, instant.second
    )


def _payload_dropped_tables(connection: Connection) -> list[str]:
    inspector = inspect(connection)
    return [
        table
        for table in FROZEN_TABLES
        if table not in PAYLOAD_KEPT_TABLES
        and PAYLOAD_COLUMN in {column["name"] for column in inspector.get_columns(table)}
    ]


def _copy_table(reading: Connection, writing: Connection, table: str, frozen_at: datetime) -> int:
    columns = [column["name"] for column in inspect(writing).get_columns(table)]
    dropped = table not in PAYLOAD_KEPT_TABLES and PAYLOAD_COLUMN in columns
    selected = ", ".join(
        f"NULL AS {name}" if dropped and name == PAYLOAD_COLUMN else name for name in columns
    )
    known = (
        f" WHERE {KNOWLEDGE_TIME_COLUMN} <= :frozen_at" if KNOWLEDGE_TIME_COLUMN in columns else ""
    )
    insert = text(
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join(f':{name}' for name in columns)})"
    )
    result = reading.execution_options(stream_results=True).execute(
        text(f"SELECT {selected} FROM {table}{known}"),
        {"frozen_at": to_storage_time(frozen_at)},
    )
    copied = 0
    for rows in result.partitions(_COPY_BATCH_ROWS):
        writing.execute(insert, [_storage_row(row._mapping) for row in rows])
        copied += len(rows)
    return copied


def _storage_row(row: Any) -> dict[str, Any]:
    """Bind instants as aware UTC, the one form SQLite stores; PostgreSQL returns session time."""
    return {
        name: value.astimezone(UTC)
        if isinstance(value, datetime) and value.tzinfo is not None
        else value
        for name, value in row.items()
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _warnings(source: Engine, manifest: FreezeManifest) -> list[str]:
    """What the operator must know of a freeze that was made but may miss imported data."""
    if manifest.unverified_sources:
        sources = ", ".join(
            f"{source_id}: {state}" for source_id, state in manifest.unverified_sources.items()
        )
        return [
            f"this freeze is unverified ({sources}); a model trained on it cannot be handed off"
        ]
    if not settings.raw_import_enabled and _was_imported_into(source):
        return [
            "importing is not enabled here, but this database holds import states; the freeze was "
            "neither preceded by an import nor checked. Run from a directory whose settings are "
            "the main checkout's"
        ]
    return []


def _was_imported_into(source: Engine) -> bool:
    # WHY-NOT(has_table): a stack that never imported may run a program older than this table.
    return inspect(source).has_table(STATUS_TABLE) and any(
        record.status is not None for record in read_import_records(source).values()
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument(
        ALLOW_UNVERIFIED_FLAG,
        action="store_true",
        help="Freeze even if the import has not verified every source, and say so in the manifest.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Freeze the TimescaleDB store now and print the freeze file and its SHA-256.

    Exits 1 without writing a file when a source the freeze reads is not verified.
    """
    args = _parser().parse_args(argv)
    checkout = GitCheckout(Path.cwd())
    main_checkout = checkout.main_checkout().directory
    source = get_timescale_engine()
    try:
        frozen = freeze_after_import(
            source,
            main_checkout / settings.DATA_DIR / FREEZES_SUBDIR,
            git_revision=checkout.head(),
            mirror_directory=main_checkout / settings.raw_responses_dir,
            allow_unverified=args.allow_unverified,
        )
    except UnverifiedImportError as error:
        print(error, file=sys.stderr)
        return 1
    manifest = read_freeze_manifest(frozen)
    print(frozen)
    print(f"sha256 {manifest.sha256}")
    for warning in _warnings(source, manifest):
        print(f"WARNING: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
