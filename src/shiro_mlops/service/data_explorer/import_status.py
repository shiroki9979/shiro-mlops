"""Each source's persisted import state for the status endpoint; a request never imports.

It reads what ``shiro_mlops.raw_import`` left in the database and reaches neither S3 nor the
importer (ADR-0021 §2.5).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import.status import SourceImportRecord, read_import_records
from shiro_mlops.service.data_explorer.schemas import ImportSourceStatus
from shiro_mlops.service.data_explorer.timefmt import format_taiwan_time


def read_import_statuses(engine: Engine) -> list[ImportSourceStatus] | None:
    """Every source's state; ``None`` when this stack does not import, whatever rows remain."""
    if not settings.raw_import_enabled:
        return None
    return [_source_status(record) for record in read_import_records(engine).values()]


def _source_status(record: SourceImportRecord) -> ImportSourceStatus:
    status = record.status
    if status is None:
        return ImportSourceStatus(
            source_id=record.source_id,
            state="never_imported",
            last_verified_at=None,
            last_error_kind=None,
            last_error_at=None,
            unparseable_count=0,
        )
    error = status.last_error
    return ImportSourceStatus(
        source_id=record.source_id,
        state=status.state.value,
        last_verified_at=_time_or_none(status.last_verified_at),
        last_error_kind=None if error is None else error.kind.value,
        last_error_at=None if error is None else _time_or_none(error.at),
        unparseable_count=status.unparseable_count,
    )


def _time_or_none(value: datetime | None) -> str | None:
    return None if value is None else format_taiwan_time(value)
