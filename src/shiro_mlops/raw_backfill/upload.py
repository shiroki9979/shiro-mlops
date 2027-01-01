"""Choosing what to upload and uploading it, with every check done before the first write."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy.engine import Connection

from shiro_mlops.raw_backfill.audit import Audit, AuditedObject, audit_rows
from shiro_mlops.raw_backfill.rebuild import Problem, rebuild_objects
from shiro_mlops.raw_backfill.targets import Target
from shiro_mlops.raw_responses.destinations import ObjectExistsError

logger = logging.getLogger(__name__)

_PROGRESS_EVERY = 1000


class AuditNotPassedError(Exception):
    """The source rows have problems; nothing was written."""

    def __init__(self, audit: Audit) -> None:
        super().__init__(f"the audit found {len(audit.problems)} problems; nothing was written")
        self.audit = audit


class ConflictingObjectsError(Exception):
    """The target holds other content at ``keys``; nothing at them was changed.

    Found before the first write, unless another writer took the key during the upload.
    """

    def __init__(self, keys: Iterable[str]) -> None:
        self.keys = tuple(keys)
        super().__init__(f"{len(self.keys)} objects exist with other content")


@dataclass(frozen=True)
class Selection:
    """What an upload would write, and the forecast versions it leaves for later."""

    wanted: tuple[AuditedObject, ...]
    excluded: tuple[AuditedObject, ...]


@dataclass(frozen=True)
class UploadReport:
    """How many objects were written, were already there, and were left out."""

    written: int
    skipped: int
    excluded: int


def select(audit: Audit, *, include_refetched_forecasts: bool = False) -> Selection:
    """Leave out each dataset's version fetched last, unless told to include it.

    While the host still ingests, the hourly run may fetch that version again and change its row,
    which the object, written once, could not follow.
    """
    if include_refetched_forecasts:
        return Selection(audit.objects, ())
    return Selection(
        wanted=tuple(obj for obj in audit.objects if not obj.still_refetched),
        excluded=tuple(obj for obj in audit.objects if obj.still_refetched),
    )


def upload(
    conn: Connection, target: Target, *, include_refetched_forecasts: bool = False
) -> UploadReport:
    """Write every selected object the target lacks.

    ``conn`` comes from ``shiro_mlops.raw_backfill.rebuild.reading``, so the rows written are the
    rows checked.

    Raises
    ------
    AuditNotPassedError
        The rows have problems; nothing was written.
    ConflictingObjectsError
        The target holds other content at a key. When found by the checks, nothing was written.
    TargetError
        The target could not be listed, read or written. What was written stays; uploading again
        goes on from it.
    """
    audit = audit_rows(conn)
    if not audit.passed:
        raise AuditNotPassedError(audit)
    selection = select(audit, include_refetched_forecasts=include_refetched_forecasts)
    missing = _missing(selection.wanted, target)
    written = _write(conn, target, missing) if missing else 0
    return UploadReport(
        written=written,
        skipped=len(selection.wanted) - written,
        excluded=len(selection.excluded),
    )


def _missing(wanted: tuple[AuditedObject, ...], target: Target) -> set[str]:
    """The keys to write, once every object already there proved to have the same content."""
    existing = target.existing_keys()
    conflicts = [
        obj.key
        for obj in wanted
        if obj.key in existing and target.content_sha256(obj.key) != obj.content_sha256
    ]
    if conflicts:
        raise ConflictingObjectsError(conflicts)
    return {obj.key for obj in wanted} - existing


def _write(conn: Connection, target: Target, missing: set[str]) -> int:
    """Write the objects at ``missing`` and return how many another writer had not written first."""
    written = handled = 0
    for item in rebuild_objects(conn):
        if isinstance(item, Problem):
            raise RuntimeError(f"the rows changed during the upload: {item.item} at {item.row}")
        if item.obj.key not in missing:
            continue
        try:
            target.put(item.obj)
            written += 1
        except ObjectExistsError:
            if target.content_sha256(item.obj.key) != item.obj.metadata.content_sha256:
                raise ConflictingObjectsError([item.obj.key]) from None
        handled += 1
        if handled % _PROGRESS_EVERY == 0:
            logger.info("%s of %s objects done", handled, len(missing))
    return written
