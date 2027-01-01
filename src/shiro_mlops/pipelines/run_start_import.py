"""The raw-response import as a Dagster run uses it: called once, logged, and kept as metadata.

An asset or op that reads ingested tables calls ``import_before_reading`` before its first read
(ADR-0021 §2.4); waiting and retrying stay in ``shiro_mlops.raw_import.run_start``. Within a
training run only ``{task_id}__features`` imports: ``{task_id}__model``, whose evaluation gate
reads the tables again, and ``{task_id}__monitoring`` rely on that import. Re-executed without
the features, monitoring imports for itself but the model asset does not: it reads the tables as
they stand. The runs that read derived results alone, the forecast track record and the Forecast
View export, do not import. Where this stack does not import, a run is left exactly as it was.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Protocol

from dagster import AssetExecutionContext, MetadataValue, OpExecutionContext
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import.run_start import RunStartImport, import_at_run_start
from shiro_mlops.raw_import.status import SourceImportRecord, import_status_payload


class OnDatabase(Protocol):
    """The run's repository, of which the import needs only the database."""

    @property
    def engine(self) -> Engine: ...


def import_before_reading(
    context: AssetExecutionContext | OpExecutionContext,
    repository: OnDatabase,
    *,
    reads: Sequence[str],
    full_comparison_as_of: datetime | None,
    time_limit: timedelta | None = None,
) -> RunStartImport | None:
    """Import every source, or do nothing and return ``None`` where this stack does not import.

    ``full_comparison_as_of`` is the run's as_of, whose date decides whether today's full
    comparison is still to do; ``None`` never asks for one. Each source of ``reads`` left
    unverified is logged as a warning.
    """
    if not settings.raw_import_enabled:
        return None
    imported = import_at_run_start(
        repository.engine,
        reads=reads,
        full_comparison_day=None if full_comparison_as_of is None else full_comparison_as_of.date(),
        time_limit=time_limit,
    )
    for source in imported.unverified():
        context.log.warning("Raw-response import left %s", source)
    return imported


def import_metadata(imported: RunStartImport | None) -> dict[str, MetadataValue]:
    """Run metadata: the attempts and their results, and every source's state; empty for ``None``."""
    if imported is None:
        return {}
    unverified = imported.unverified()
    return {
        "raw_import_result": MetadataValue.text(
            "; ".join(str(source) for source in unverified) or "verified"
        ),
        "raw_import_attempt_count": MetadataValue.int(len(imported.attempts)),
        "raw_import_attempts": MetadataValue.json(
            [
                {
                    "outcome": attempt.outcome.value,
                    "full_comparison": attempt.full_comparison,
                    "unverified": {
                        source_id: state.value for source_id, state in attempt.unverified.items()
                    },
                    "error": attempt.error,
                }
                for attempt in imported.attempts
            ]
        ),
        **import_state_metadata(imported.records),
    }


def import_state_metadata(records: Mapping[str, SourceImportRecord]) -> dict[str, MetadataValue]:
    """Every source's persisted import state, for a run that reports it without importing."""
    return {"raw_import_sources": MetadataValue.json(import_status_payload(records))}
