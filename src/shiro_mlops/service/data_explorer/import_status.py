"""Each source's persisted import state and how the last import ended, for the status endpoint; a
request never imports.

It reads what ``shiro_mlops.raw_import`` left in the database and reaches neither S3 nor the
importer (ADR-0021 §2.5).
"""

from __future__ import annotations

from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import.status import SourceImportRecord, read_import_records, read_last_import
from shiro_mlops.service.data_explorer.schemas import ImportSourceStatus, LastImportStatus
from shiro_mlops.service.data_explorer.timefmt import format_taiwan_time


def read_import_statuses(engine: Engine) -> list[ImportSourceStatus] | None:
    """Every source's state; ``None`` when this stack does not import, whatever rows remain."""
    if not settings.raw_import_enabled:
        return None
    return [_source_status(record) for record in read_import_records(engine).values()]


def read_last_import_status(engine: Engine) -> LastImportStatus | None:
    """How the last import ended; ``None`` when none was recorded or this stack does not import."""
    if not settings.raw_import_enabled:
        return None
    last = read_last_import(engine)
    if last is None:
        return None
    return LastImportStatus(
        outcome=last.outcome, ended_at=format_taiwan_time(last.ended_at), error=last.error
    )


def _source_status(record: SourceImportRecord) -> ImportSourceStatus:
    status = record.status
    verified_at = None if status is None else status.last_verified_at
    error = None if status is None else status.last_error
    return ImportSourceStatus(
        source_id=record.source_id,
        state=record.state,
        last_verified_at=None if verified_at is None else format_taiwan_time(verified_at),
        last_error_kind=None if error is None else error.kind.value,
        last_error_at=None if error is None else format_taiwan_time(error.at),
        unparseable_count=0 if status is None else status.unparseable_count,
    )
