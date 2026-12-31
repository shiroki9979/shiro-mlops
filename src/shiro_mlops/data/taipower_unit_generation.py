"""Parse Taipower unit net-generation payloads into batches; the HTTP adapter fetches them."""

from __future__ import annotations

import json
import logging
import math
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

DEFAULT_UNIT_GENERATION_URL = (
    "https://service.taipower.com.tw/data/opendata/apply/file/d006001/001.json"
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SOURCE_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
INVALID_UNIT_IDENTIFIERS = frozenset({"-", "n/a", "none", "null"})
_AGREED_MISSING_NUMERIC = frozenset({"", "-", "n/a"})


class UnitGenerationParseError(ValueError):
    """Raised when a unit-generation payload yields no valid snapshots."""


class UnitGenerationFormatError(ValueError):
    """Raised when a unit-generation field contains a non-agreed format error."""


@dataclass(frozen=True)
class TaipowerUnitGenerationSnapshot:
    """Typed net generation of one unit at one observation slot.

    The source response the snapshot came from belongs to its ``TaipowerUnitGenerationBatch``.
    """

    observed_at: datetime
    unit_type: str
    unit_name: str
    source_time: datetime
    capacity_mw: float | None
    net_generation_mw: float | None
    capacity_ratio_pct: float | None
    remark: str | None

    def __post_init__(self) -> None:
        if not is_valid_unit_identity(self.unit_type):
            raise ValueError(f"Invalid unit_type: {self.unit_type!r}")
        if not is_valid_unit_identity(self.unit_name):
            raise ValueError(f"Invalid unit_name: {self.unit_name!r}")
        if self.capacity_mw is not None and (
            math.isnan(self.capacity_mw) or math.isinf(self.capacity_mw)
        ):
            raise ValueError(f"Invalid capacity_mw: {self.capacity_mw!r}")
        if self.net_generation_mw is not None and (
            math.isnan(self.net_generation_mw) or math.isinf(self.net_generation_mw)
        ):
            raise ValueError(f"Invalid net_generation_mw: {self.net_generation_mw!r}")
        if self.capacity_ratio_pct is not None and (
            math.isnan(self.capacity_ratio_pct) or math.isinf(self.capacity_ratio_pct)
        ):
            raise ValueError(f"Invalid capacity_ratio_pct: {self.capacity_ratio_pct!r}")


@dataclass(frozen=True)
class TaipowerUnitGenerationBatch:
    """One successful source response and the unit snapshots parsed from it.

    The response is kept once per observation slot, not on every snapshot. It holds every
    ``aaData`` row as published, including rows the parser skipped, and is ``None`` on a batch
    imported from its object (ADR-0021). ``skipped_rows`` says why the parser skipped each row it
    did; it is not stored, so it takes no part in equality.
    """

    observed_at: datetime
    raw_payload: dict[str, Any] | None
    snapshots: tuple[TaipowerUnitGenerationSnapshot, ...]
    skipped_rows: tuple[str, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        if not self.snapshots:
            raise ValueError("A unit-generation batch needs at least one snapshot")
        stray = [s.observed_at for s in self.snapshots if s.observed_at != self.observed_at]
        if stray:
            raise ValueError(
                f"Snapshot observed_at {stray[0]!r} differs from batch observed_at "
                f"{self.observed_at!r}"
            )


def _strip_noise(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\ufeff", "").strip()


def is_valid_unit_identity(value: Any) -> bool:
    """Return whether a normalized unit identity is usable as part of a snapshot key."""
    cleaned = _strip_noise(value)
    return bool(cleaned) and cleaned.lower() not in INVALID_UNIT_IDENTIFIERS


def _normalize_unit_identity(raw: Any) -> str | None:
    """A unit type or name as a snapshot key part, or ``None`` when it is not a usable identity.

    The source now and then carries HTML fragments such as ``</b>``; they are removed first.
    """
    if raw is None:
        return None
    cleaned = _HTML_TAG_RE.sub("", _strip_noise(raw)).strip()
    if not is_valid_unit_identity(cleaned):
        return None
    return cleaned


def _parse_optional_mw(raw: Any, field_name: str = "mw") -> float | None:
    if raw is None:
        return None
    cleaned = _strip_noise(raw)
    if cleaned.lower() in _AGREED_MISSING_NUMERIC:
        return None
    try:
        val = float(cleaned)
    except (ValueError, TypeError) as exc:
        raise UnitGenerationFormatError(f"Invalid numeric value for {field_name}: {raw!r}") from exc
    if math.isnan(val) or math.isinf(val):
        raise UnitGenerationFormatError(f"Non-finite numeric value for {field_name}: {raw!r}")
    return val


def _parse_optional_ratio_pct(raw: Any, field_name: str = "ratio_pct") -> float | None:
    if raw is None:
        return None
    cleaned = _strip_noise(raw)
    if cleaned.lower() in _AGREED_MISSING_NUMERIC:
        return None
    numeric_text = cleaned[:-1].strip() if cleaned.endswith("%") else cleaned
    if "%" in numeric_text:
        raise UnitGenerationFormatError(f"Invalid percentage value for {field_name}: {raw!r}")
    try:
        val = float(numeric_text)
    except (ValueError, TypeError) as exc:
        raise UnitGenerationFormatError(
            f"Invalid percentage value for {field_name}: {raw!r}"
        ) from exc
    if math.isnan(val) or math.isinf(val):
        raise UnitGenerationFormatError(f"Non-finite percentage value for {field_name}: {raw!r}")
    return val


def _parse_optional_remark(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = _strip_noise(raw)
    if not cleaned:
        return None
    return cleaned


def _parse_source_time(raw: Any) -> datetime | None:
    cleaned = _strip_noise(raw)
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, _SOURCE_DATETIME_FORMAT)
    except ValueError:
        return None


def _parse_row(
    row: Any,
    *,
    observed_at: datetime,
    source_time: datetime,
) -> TaipowerUnitGenerationSnapshot:
    if not isinstance(row, dict):
        raise UnitGenerationFormatError(f"Row is not an object: {row!r}")
    unit_type = _normalize_unit_identity(row.get("機組類型"))
    unit_name = _normalize_unit_identity(row.get("機組名稱"))
    if unit_type is None or unit_name is None:
        raise UnitGenerationFormatError(
            "Missing or invalid unit identity: "
            f"unit_type={row.get('機組類型')!r}, unit_name={row.get('機組名稱')!r}"
        )
    try:
        capacity_mw = _parse_optional_mw(row.get("裝置容量(MW)"), "裝置容量(MW)")
        net_generation_mw = _parse_optional_mw(row.get("淨發電量(MW)"), "淨發電量(MW)")
        capacity_ratio_pct = _parse_optional_ratio_pct(
            row.get("淨發電量/裝置容量比(%)"), "淨發電量/裝置容量比(%)"
        )
    except UnitGenerationFormatError as exc:
        raise UnitGenerationFormatError(f"({unit_type}, {unit_name}) {exc}") from exc

    return TaipowerUnitGenerationSnapshot(
        observed_at=observed_at,
        unit_type=unit_type,
        unit_name=unit_name,
        source_time=source_time,
        capacity_mw=capacity_mw,
        net_generation_mw=net_generation_mw,
        capacity_ratio_pct=capacity_ratio_pct,
        remark=_parse_optional_remark(row.get("備註")),
    )


def parse_unit_generation_payload(
    payload: dict[str, Any],
    *,
    observed_at: datetime,
) -> TaipowerUnitGenerationBatch:
    """Validate unit-generation JSON rows into a batch of typed snapshots; skip incomplete rows.

    The batch's ``skipped_rows`` says which rows were skipped and why.
    """
    if not isinstance(payload, dict):
        raise UnitGenerationParseError("Payload must be a JSON object")

    source_datetime = _strip_noise(payload.get("DateTime", ""))
    source_time = _parse_source_time(source_datetime)
    if source_time is None:
        raise UnitGenerationParseError("Missing or invalid DateTime")

    rows = payload.get("aaData")
    if not isinstance(rows, list):
        raise UnitGenerationParseError("Payload missing aaData list")

    snapshots: list[TaipowerUnitGenerationSnapshot] = []
    skipped_rows: list[str] = []
    for number, row in enumerate(rows, start=1):
        try:
            snapshots.append(_parse_row(row, observed_at=observed_at, source_time=source_time))
        except UnitGenerationFormatError as exc:
            logger.warning("Skipping unit generation row %s: %s", number, exc)
            skipped_rows.append(f"row {number}: {exc}")

    if not snapshots:
        raise UnitGenerationParseError("No valid unit rows")
    return TaipowerUnitGenerationBatch(
        observed_at=observed_at,
        raw_payload=deepcopy(payload),
        snapshots=tuple(snapshots),
        skipped_rows=tuple(skipped_rows),
    )


class UnitGenerationSource(Protocol):
    """Port that fetches the raw unit-generation payload; parsing stays in this module."""

    def fetch_payload(self) -> dict[str, Any]:
        """Return the decoded JSON object exactly as the source published it."""
        ...


class TaipowerUnitGenerationClient:
    """HTTP adapter for the Taipower unit net-generation open-data endpoint."""

    def __init__(
        self,
        base_url: str = DEFAULT_UNIT_GENERATION_URL,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url
        self._transport = transport

    def fetch_payload(self) -> dict[str, Any]:
        """Fetch and decode the raw JSON payload from Taipower."""
        with httpx.Client(timeout=10.0, transport=self._transport) as client:
            response = client.get(self.base_url)
            response.raise_for_status()
            try:
                payload = json.loads(response.content.decode("utf-8-sig"))
            except json.JSONDecodeError as error:
                raise UnitGenerationParseError("Response is not valid JSON") from error
        if not isinstance(payload, dict):
            raise UnitGenerationParseError("Response JSON must be an object")
        return payload
