"""Pydantic contracts for Data Explorer status and list envelopes."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from shiro_mlops.raw_import.status import KeptOutcome, ReportedImportState
from shiro_mlops.service.data_explorer.status import Completeness, FreshnessState, Overall


class EmptyDatasetStatus(BaseModel):
    """A dataset with no ingested rows: freshness and completeness are not judged."""

    kind: Literal["empty"] = "empty"
    id: str
    label: str
    overall: Literal["warning"] = "warning"
    href: str


class PopulatedDatasetStatus(BaseModel):
    """Explainable operational status for one dataset that has rows."""

    kind: Literal["populated"] = "populated"
    id: str
    label: str
    freshness: FreshnessState
    completeness: Completeness
    overall: Overall
    latest_source_at: str
    latest_ingested_at: str
    ingestion_age_seconds: int
    source_age_seconds: int
    missing_identifiers: list[str]
    latest_release_stale: bool | None = Field(
        default=None,
        description=(
            "Whether the dataset's newest release was issued more than seven hours ago; "
            "null for a dataset that does not flag stale releases. "
            "A coarse dataset-level signal; it does not decide whether a single prediction "
            "request degrades, which depends on the version supplying each weather value."
        ),
    )
    href: str


DatasetStatus = Annotated[EmptyDatasetStatus | PopulatedDatasetStatus, Field(discriminator="kind")]


class ImportSourceStatus(BaseModel):
    """One raw-response source's import state, as its last import left it in the database."""

    source_id: str
    state: ReportedImportState = Field(
        description=(
            "verified: everything the last import listed is ingested or recorded as unparseable; "
            "unreachable: its objects could not be listed or read; inconsistent: a listed object "
            "is missing from the import ledger or differs from it; never_imported: no import of "
            "it was ever recorded."
        )
    )
    last_verified_at: str | None = Field(
        description="When it was last verified (RFC 3339, +08:00); kept after a later failure."
    )
    last_error_kind: str | None = Field(
        description="Why it was last not verified; kept after a later import verifies it."
    )
    last_error_at: str | None = Field(
        description="When last_error_kind happened (RFC 3339, +08:00)."
    )
    unparseable_count: int = Field(
        description="How many of its objects are recorded as unparseable."
    )


class LastImportStatus(BaseModel):
    """How the last import of raw responses ended, as it left it in the database."""

    outcome: KeptOutcome = Field(
        description=(
            "completed: every source was judged, whether verified or not; failed: the import could "
            "not run or broke off, so the states in imports may be what earlier imports left."
        )
    )
    ended_at: str = Field(description="When it ended (RFC 3339, +08:00).")
    error: str | None = Field(
        description=(
            "Why it failed: the missing setting, or the kind of database error; null when it "
            "completed. It holds no key or password."
        )
    )


class StatusResponse(BaseModel):
    """Shared dataset and import status payload for Monitoring and Data Explorer."""

    timezone: Literal["Asia/Taipei"] = "Asia/Taipei"
    datasets: list[DatasetStatus]
    imports: list[ImportSourceStatus] | None = Field(
        default=None,
        description=(
            "Every source's import state, in the source list's order; null when this stack does "
            "not import raw responses. It never affects the datasets' freshness, completeness or "
            "overall."
        ),
    )
    last_import: LastImportStatus | None = Field(
        default=None,
        description=(
            "How the last import ended; null when this stack does not import raw responses, and "
            "when it does but no import was recorded yet. imports is null only in the first case, "
            "which tells the two apart."
        ),
    )


class ListEnvelope(BaseModel):
    """Shared cursor pagination envelope for typed list endpoints."""

    items: list[dict[str, Any]]
    next_cursor: str | None = None
    has_more: bool
    missing_slots: list[str] = Field(default_factory=list)
    timezone: Literal["Asia/Taipei"] = "Asia/Taipei"


class SeriesPoint(BaseModel):
    """One bucket start (RFC 3339, +08:00) and its value; `null` marks a missing bucket."""

    t: str
    v: float | None


class Series(BaseModel):
    """Time-ordered points for one whitelisted field and one group key."""

    field: str
    unit: str
    group: dict[str, str] = Field(
        default_factory=dict,
        description="Group column to value, e.g. {'subject': 'nationwide'}; empty when ungrouped.",
    )
    points: list[SeriesPoint]


class SeriesResponse(BaseModel):
    """Bounded chart series for one dataset window, with the bucket actually applied."""

    bucket: Literal["raw", "1h", "1d"]
    agg: Literal["avg", "min", "max"] | None = Field(
        description="Aggregation applied inside each bucket; null for raw, which ignores agg."
    )
    series: list[Series]
    timezone: Literal["Asia/Taipei"] = "Asia/Taipei"
