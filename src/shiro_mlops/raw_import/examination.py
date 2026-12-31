"""One object, from its stored bytes to its rows and ledger outcome; nothing here writes."""

import gzip
import hashlib
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath

from sqlalchemy.engine import Connection

from shiro_mlops.core.storage_time import from_storage_time_or_none
from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS, Locations, ResponseTimes
from shiro_mlops.raw_import.ledger import ImportOutcome, LedgerEntry
from shiro_mlops.raw_import.object_sources import ListedObject, ObjectSource, StoredObject
from shiro_mlops.raw_responses.objects import ObjectMetadata, object_key
from shiro_mlops.raw_responses.sources import Source

# SYNC(src/shiro_mlops/raw_responses/objects.py): _KEY_TIME_FORMAT, the fetch time a key states.
_KEY_TIME_FORMAT = "%Y%m%dT%H%M%S.%fZ"
_LONGEST_TEXT = 500


class _UnparseableObjectError(Exception):
    """The object gives no row; the message is the reason the ledger records."""


@dataclass(frozen=True)
class ExaminedObject:
    """What an object gives: its rows, ready to write, or why it gives none."""

    listed: ListedObject
    source_id: str
    fetched_at: datetime | None
    slot: datetime | None
    write_rows: Callable[[Connection], object] | None
    unparseable_reason: str | None
    warnings: tuple[str, ...]

    def ledger_entry(self, imported_at: datetime) -> LedgerEntry:
        return LedgerEntry(
            key=self.listed.key,
            source_id=self.source_id,
            etag=self.listed.etag,
            size=self.listed.size,
            fetched_at=self.fetched_at,
            slot=self.slot,
            outcome=(
                ImportOutcome.IMPORTED
                if self.unparseable_reason is None
                else ImportOutcome.UNPARSEABLE
            ),
            unparseable_reason=self.unparseable_reason,
            warnings=self.warnings,
            imported_at=imported_at,
        )


def examine(
    source: Source, listed: ListedObject, objects: ObjectSource, locations: Locations
) -> ExaminedObject:
    """Read and parse one object; whatever is wrong with its content becomes its reason.

    Failing to read it is not its content's fault and raises. An object under a key the source
    would never write is recorded without being read.
    """
    key_time = fetch_time_of(source, listed.key)
    if key_time is None:
        return _unparseable(source, listed, None, None, "the key is not one this source writes")
    stored = objects.read(listed)
    try:
        metadata = _valid_metadata(source, listed.key, stored)
    except _UnparseableObjectError as error:
        fetched_at = from_storage_time_or_none(key_time)
        return _unparseable(source, listed, fetched_at, None, str(error))
    times = ResponseTimes.of(metadata)
    try:
        raw = _verified_content(stored, metadata)
    except _UnparseableObjectError as error:
        return _unparseable(source, listed, times.fetched_at, times.slot, str(error))
    return _parsed(source, listed, times, raw, locations)


def fetch_time_of(source: Source, key: str) -> datetime | None:
    """The fetch time a key of ``source`` states, or ``None`` if the source would not write it."""
    try:
        moment = datetime.strptime(PurePosixPath(key).name.split("Z.")[0] + "Z", _KEY_TIME_FORMAT)
    except ValueError:
        return None
    fetched_at = moment.replace(tzinfo=UTC)
    return fetched_at if object_key(source, fetched_at) == key else None


def _valid_metadata(source: Source, key: str, stored: StoredObject) -> ObjectMetadata:
    try:
        metadata = ObjectMetadata.from_mapping(stored.metadata)
    except ValueError as error:
        raise _UnparseableObjectError(f"invalid metadata: {error}") from error
    if metadata.source != source.id or object_key(source, metadata.fetched_at) != key:
        raise _UnparseableObjectError(
            "invalid metadata: its source and fetch time are not the key's"
        )
    if (metadata.slot is not None) != source.has_slot:
        expected = "states no slot" if source.has_slot else "states a slot"
        raise _UnparseableObjectError(f"invalid metadata: it {expected}")
    return metadata


def _verified_content(stored: StoredObject, metadata: ObjectMetadata) -> bytes:
    try:
        raw = gzip.decompress(stored.body)
    except (OSError, EOFError, zlib.error) as error:
        raise _UnparseableObjectError(f"cannot decompress: {error}") from error
    digest = hashlib.sha256(raw).hexdigest()
    if digest != metadata.content_sha256:
        raise _UnparseableObjectError(
            f"content SHA-256 is {digest}, metadata records {metadata.content_sha256}"
        )
    return raw


def _parsed(
    source: Source, listed: ListedObject, times: ResponseTimes, raw: bytes, locations: Locations
) -> ExaminedObject:
    declaration = SOURCE_IMPORTS[source.id]
    # WHY-NOT(declaration): any exception, not the parsers' own types. The response is outside
    # data, and one no parser foresaw must be recorded and passed over, or it would stop every
    # later import at the same object. Writing the rows is not covered.
    try:
        rows = declaration.parse(raw, times, locations)
        warnings = tuple(_storable(warning) for warning in declaration.warnings(rows))
    except Exception as error:
        reason = f"{type(error).__name__}: {error}"
        return _unparseable(source, listed, times.fetched_at, times.slot, reason)
    return ExaminedObject(
        listed=listed,
        source_id=source.id,
        fetched_at=times.fetched_at,
        slot=times.slot,
        write_rows=lambda conn: declaration.write(conn, rows, times.fetched_at),
        unparseable_reason=None,
        warnings=warnings,
    )


def _unparseable(
    source: Source,
    listed: ListedObject,
    fetched_at: datetime | None,
    slot: datetime | None,
    reason: str,
) -> ExaminedObject:
    return ExaminedObject(listed, source.id, fetched_at, slot, None, _storable(reason), ())


def _storable(text: str) -> str:
    """Bound text quoted from a response, and drop the NUL PostgreSQL cannot store."""
    printable = text.replace("\0", "\\0")
    return printable if len(printable) <= _LONGEST_TEXT else f"{printable[:_LONGEST_TEXT]}…"
