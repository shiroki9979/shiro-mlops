"""Raw-response objects: their keys, gzip bodies and metadata (docs/reference/data-contracts.md §7)."""

import gzip
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from shiro_mlops.raw_responses.sources import Source

SCHEMA_VERSION = 1
SLOT_MINUTES = 10
_FETCHED_AT_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_SLOT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_KEY_TIME_FORMAT = "%Y%m%dT%H%M%S.%fZ"
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_REQUIRED_FIELDS = frozenset(
    {
        "schema-version",
        "source",
        "fetched-at",
        "source-url",
        "content-sha256",
        "format-check",
        "origin",
        "code-version",
    }
)
_OPTIONAL_FIELDS = frozenset({"slot", "original-fetched-at"})


class FormatCheck(StrEnum):
    """Whether the response parsed as its source's format."""

    MATCH = "match"
    MISMATCH = "mismatch"


class Origin(StrEnum):
    """What produced the object."""

    CLOUD_FETCH = "cloud_fetch"
    LOCAL_FETCH = "local_fetch"
    BACKFILL = "backfill"


@dataclass(frozen=True)
class Provenance:
    """What produced an object, recorded in its metadata as ``origin`` and ``code-version``."""

    origin: Origin
    code_version: str


@dataclass(frozen=True)
class ObjectMetadata:
    """What every object says about itself; S3 user metadata and the local sidecar alike.

    ``original_fetched_at`` is only on backfilled CWA objects: the ``fetched_at`` their database
    row held, which the import does not use.
    """

    source: str
    fetched_at: datetime
    slot: datetime | None
    source_url: str
    content_sha256: str
    format_check: FormatCheck
    origin: Origin
    code_version: str
    original_fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "fetched_at", _as_utc(self.fetched_at))
        if self.slot is not None:
            object.__setattr__(self, "slot", _as_utc(self.slot))
        if self.original_fetched_at is not None:
            object.__setattr__(self, "original_fetched_at", _as_utc(self.original_fetched_at))
        for name in ("source", "source_url", "code_version"):
            value = getattr(self, name)
            if not value or not value.isascii() or not value.isprintable():
                raise ValueError(f"metadata {name} must be non-empty printable ASCII")
        if not _SHA256_PATTERN.fullmatch(self.content_sha256):
            raise ValueError("metadata content_sha256 must be 64 lowercase hex digits")

    def to_mapping(self) -> dict[str, str]:
        """Encode as string pairs that fit S3 user metadata; optional fields only when present."""
        mapping = {
            "schema-version": str(SCHEMA_VERSION),
            "source": self.source,
            "fetched-at": self.fetched_at.strftime(_FETCHED_AT_FORMAT),
            "source-url": self.source_url,
            "content-sha256": self.content_sha256,
            "format-check": self.format_check.value,
            "origin": self.origin.value,
            "code-version": self.code_version,
        }
        if self.slot is not None:
            mapping["slot"] = self.slot.strftime(_SLOT_FORMAT)
        if self.original_fetched_at is not None:
            mapping["original-fetched-at"] = self.original_fetched_at.strftime(_FETCHED_AT_FORMAT)
        return mapping

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, str]) -> "ObjectMetadata":
        """Decode what ``to_mapping`` wrote; unknown versions, fields or values are rejected."""
        fields = set(mapping)
        missing = sorted(_REQUIRED_FIELDS - fields)
        unexpected = sorted(fields - _REQUIRED_FIELDS - _OPTIONAL_FIELDS)
        if missing or unexpected:
            raise ValueError(f"metadata fields missing {missing}, unexpected {unexpected}")
        if mapping["schema-version"] != str(SCHEMA_VERSION):
            raise ValueError(f"unsupported metadata schema-version {mapping['schema-version']!r}")
        slot = mapping.get("slot")
        original = mapping.get("original-fetched-at")
        return cls(
            source=mapping["source"],
            fetched_at=_parse_utc(mapping["fetched-at"], _FETCHED_AT_FORMAT),
            slot=None if slot is None else _parse_utc(slot, _SLOT_FORMAT),
            source_url=mapping["source-url"],
            content_sha256=mapping["content-sha256"],
            format_check=FormatCheck(mapping["format-check"]),
            origin=Origin(mapping["origin"]),
            code_version=mapping["code-version"],
            original_fetched_at=(
                None if original is None else _parse_utc(original, _FETCHED_AT_FORMAT)
            ),
        )


@dataclass(frozen=True)
class RawResponseObject:
    """One object ready to write: its key, gzipped body and metadata."""

    key: str
    body: bytes
    metadata: ObjectMetadata


def object_key(source: Source, fetched_at: datetime) -> str:
    """``source=<id>/date=<UTC date>/<UTC fetch time>.<ext>.gz``; sorts in fetch-time order."""
    moment = _as_utc(fetched_at)
    return (
        f"source={source.id}/date={moment:%Y-%m-%d}/"
        f"{moment.strftime(_KEY_TIME_FORMAT)}.{source.format.value}.gz"
    )


def slot_of(fetched_at: datetime) -> datetime:
    """The ten-minute slot a Taipower response belongs to: its fetch time, floored."""
    moment = _as_utc(fetched_at)
    return moment.replace(second=0, microsecond=0) - timedelta(minutes=moment.minute % SLOT_MINUTES)


def build_object(
    source: Source,
    fetched_at: datetime,
    raw: bytes,
    format_check: FormatCheck,
    provenance: Provenance,
) -> RawResponseObject:
    """The object for one response, its raw bytes gzipped as they arrived."""
    metadata = ObjectMetadata(
        source=source.id,
        fetched_at=fetched_at,
        slot=slot_of(fetched_at) if source.has_slot else None,
        source_url=source.url,
        content_sha256=hashlib.sha256(raw).hexdigest(),
        format_check=format_check,
        origin=provenance.origin,
        code_version=provenance.code_version,
    )
    return RawResponseObject(
        key=object_key(source, fetched_at),
        body=gzip.compress(raw, mtime=0),
        metadata=metadata,
    )


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("fetch times must carry a timezone")
    return moment.astimezone(UTC)


def _parse_utc(text: str, layout: str) -> datetime:
    """Only the exact text ``strftime(layout)`` writes; ``strptime`` alone accepts short fractions."""
    moment = datetime.strptime(text, layout).replace(tzinfo=UTC)
    if moment.strftime(layout) != text:
        raise ValueError(f"metadata time {text!r} is not in the {layout} layout")
    return moment
