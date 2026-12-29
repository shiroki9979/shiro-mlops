"""Power datasets: hourly load, national and regional supply-demand, unit generation.

The supply-demand tables store Taipower's 萬瓩 columns; power fields are exposed in MW
(萬瓩 × 10) under the same names in the list and the series, and percentages stay as stored.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from shiro_mlops.data.hourly_actual_load_store import REGIONAL_SNAPSHOT_SUM_SOURCE
from shiro_mlops.data.taipower_regional_supply_demand import REGIONAL_SUPPLY_DEMAND_REGIONS
from shiro_mlops.service.data_explorer.datasets.definition import (
    AlwaysComplete,
    Clauses,
    Dataset,
    Exact,
    GapMembers,
    GapPolicy,
    LastCompletedHours,
    LatestSlot,
    OneOf,
    Page,
    Pinned,
    Row,
    TrailingWindow,
    each,
)
from shiro_mlops.service.data_explorer.db import ExplorerDb
from shiro_mlops.service.data_explorer.series import SeriesField, SeriesOptions
from shiro_mlops.service.data_explorer.values import (
    WAN_KW_TO_MW,
    format_row_time,
    optional_time,
    row_time,
    to_float,
    to_mw,
)

POWER_UNIT = "MW"
PERCENT_UNIT = "%"
TEN_MINUTES = timedelta(minutes=10)
COMPLETENESS_VALUES = ("complete", "incomplete")
LOAD_HOUR_DUE_AFTER = timedelta(hours=1)
"""An hourly load row labels the hour it summarises, so the hour is due once it has ended."""
# SYNC(src/shiro_mlops/pipelines/schedules.py, docs/reference/data-explorer.md): derivation cron.
LOAD_DERIVATION_GRACE = timedelta(minutes=10)
"""The derivation runs at five past each hour and only reads stored snapshots, so it has
stored the ended hour by ten past."""


HOURLY_LOAD_SERIES = SeriesOptions(
    fields={"load_mw": SeriesField(sql="load_mw", unit=POWER_UNIT)},
    group_columns=("subject",),
    description="""Chart series of hourly load per subject over an exact closed window of up to 92 days.

    `bucket=auto` picks the finest of raw, 1h and 1d that keeps every series within 1,200
    points and all series within 10,000 points; an explicit bucket over those limits is
    rejected with 422 and a machine-readable `suggested_bucket`.
    """,
    fields_description="Hourly load fields a series request may name.",
    slot_lag=LOAD_HOUR_DUE_AFTER,
)


def _power(wan_kw_column: str) -> SeriesField:
    return SeriesField(sql=f"{wan_kw_column} * {WAN_KW_TO_MW}", unit=POWER_UNIT)


def _national_field(name: str) -> SeriesField:
    if name.endswith("_pct"):
        return SeriesField(sql=name, unit=PERCENT_UNIT)
    return _power(name.removesuffix("_mw") + "_wan_kw")


# SYNC(frontend/apps/engineering-console/src/components/data-explorer/catalog.ts): NATIONAL_FIELD_OPTIONS, fields and units.
NATIONAL_SERIES = SeriesOptions(
    fields={
        name: _national_field(name)
        for name in (
            "curr_load_mw",
            "real_hr_maxi_sply_capacity_mw",
            "curr_util_rate_pct",
            "fore_maxi_sply_capacity_mw",
            "fore_peak_dema_load_mw",
            "fore_peak_resv_capacity_mw",
            "fore_peak_resv_rate_pct",
            "yday_maxi_sply_capacity_mw",
            "yday_peak_dema_load_mw",
            "yday_peak_resv_capacity_mw",
            "yday_peak_resv_rate_pct",
        )
    },
    default_fields=("curr_load_mw", "real_hr_maxi_sply_capacity_mw"),
    group_columns=(),
    description="""Ungrouped national supply-demand series in MW or percent over a closed window.

    `fields` defaults to `curr_load_mw` and `real_hr_maxi_sply_capacity_mw`, whose distance
    is the supply margin. Bucket, aggregation and point limits follow the shared series
    contract.
    """,
    fields_description=(
        "National supply-demand power (MW) and percentage fields a series request may name."
    ),
)


# SYNC(frontend/apps/engineering-console/src/components/data-explorer/catalog.ts): REGIONAL_FIELD_OPTIONS, fields and units.
REGIONAL_SERIES = SeriesOptions(
    fields={
        "load_mw": _power("load_wan_kw"),
        "generation_mw": _power("generation_wan_kw"),
    },
    default_fields=("load_mw",),
    group_columns=("region",),
    description="""Regional supply-demand series in MW, one series per region and field.

    Always grouped by `region`; there is no four-region total. `fields` defaults to
    `load_mw`. A region absent from a bucket yields a `null` point in that region's series.
    """,
    fields_description="Regional supply-demand power fields a series request may name.",
)


UNIT_GENERATION_SERIES = SeriesOptions(
    fields={
        "net_generation_mw": SeriesField(sql="net_generation_mw", unit=POWER_UNIT),
        "capacity_mw": SeriesField(sql="capacity_mw", unit=POWER_UNIT),
    },
    group_columns=("unit_type",),
    description="""Chart series of unit generation per unit type, or as one total, over up to 92 days.

    Members sharing a timestamp are summed first (NULL members are skipped, not read as 0),
    then the time aggregation runs over those totals: `1h` `max` is the highest 10-minute
    total within the hour. `unit_type` and `unit_name` narrow the summed members;
    `group_by=none` returns one series for every remaining member.
    """,
    fields_description="Additive unit-generation power fields a series request may name.",
    group_by_description=(
        "Unit-generation series grouping: per unit type, or one total over every member."
    ),
    member_sum=True,
    default_fields=("net_generation_mw",),
    # SYNC(frontend/apps/engineering-console/src/components/data-explorer/catalog.ts): unit_generation groupOptions, default first.
    group_options={"unit_type": ("unit_type",), "none": ()},
)


def _hourly_load_item(row: Row) -> dict[str, Any]:
    return {
        "datetime": format_row_time(row, "time"),
        "subject": row["subject"],
        "load_mw": float(row["load_mw"]),
        "ingested_at": format_row_time(row, "created_at"),
    }


HOURLY_LOAD = Dataset(
    id="hourly_load",
    label="逐時用電負載",
    href="/data/power/load",
    api_path="/data/power/load",
    list_description="List persisted hourly electricity load rows.",
    cadence=timedelta(hours=1),
    max_days=31,
    relation="raw_taipower_load",
    time_column="time",
    sort=("time", "subject"),
    instant_columns=frozenset({"time"}),
    list_columns=("time", "subject", "load_mw", "created_at"),
    project=each(_hourly_load_item),
    status_policy=LastCompletedHours(hours=24),
    pinned=(Pinned("source = :source", {"source": REGIONAL_SNAPSHOT_SUM_SOURCE}),),
    filters=(Exact(name="subject", narrows_gaps=True),),
    gaps=GapPolicy(slot_lag=LOAD_HOUR_DUE_AFTER),
    ingestion_grace=LOAD_DERIVATION_GRACE,
    series=HOURLY_LOAD_SERIES,
)


def _national_item(row: Row) -> dict[str, Any]:
    return {
        "observed_at": format_row_time(row, "observed_at"),
        "source_publish_time": optional_time(row["source_publish_time"]),
        "curr_load_mw": to_mw(row["curr_load_wan_kw"]),
        "curr_load_wan_kw": to_float(row["curr_load_wan_kw"]),
        "curr_util_rate_pct": to_float(row["curr_util_rate_pct"]),
        "fore_maxi_sply_capacity_mw": to_mw(row["fore_maxi_sply_capacity_wan_kw"]),
        "fore_maxi_sply_capacity_wan_kw": to_float(row["fore_maxi_sply_capacity_wan_kw"]),
        "fore_peak_dema_load_mw": to_mw(row["fore_peak_dema_load_wan_kw"]),
        "fore_peak_dema_load_wan_kw": to_float(row["fore_peak_dema_load_wan_kw"]),
        "fore_peak_resv_capacity_mw": to_mw(row["fore_peak_resv_capacity_wan_kw"]),
        "fore_peak_resv_capacity_wan_kw": to_float(row["fore_peak_resv_capacity_wan_kw"]),
        "fore_peak_resv_rate_pct": to_float(row["fore_peak_resv_rate_pct"]),
        "fore_peak_resv_indicator": row["fore_peak_resv_indicator"],
        "fore_peak_hour_range": row["fore_peak_hour_range"],
        "yday_date": str(row["yday_date"]) if row["yday_date"] is not None else None,
        "yday_maxi_sply_capacity_mw": to_mw(row["yday_maxi_sply_capacity_wan_kw"]),
        "yday_maxi_sply_capacity_wan_kw": to_float(row["yday_maxi_sply_capacity_wan_kw"]),
        "yday_peak_dema_load_mw": to_mw(row["yday_peak_dema_load_wan_kw"]),
        "yday_peak_dema_load_wan_kw": to_float(row["yday_peak_dema_load_wan_kw"]),
        "yday_peak_resv_capacity_mw": to_mw(row["yday_peak_resv_capacity_wan_kw"]),
        "yday_peak_resv_capacity_wan_kw": to_float(row["yday_peak_resv_capacity_wan_kw"]),
        "yday_peak_resv_rate_pct": to_float(row["yday_peak_resv_rate_pct"]),
        "yday_peak_resv_indicator": row["yday_peak_resv_indicator"],
        "real_hr_maxi_sply_capacity_mw": to_mw(row["real_hr_maxi_sply_capacity_wan_kw"]),
        "real_hr_maxi_sply_capacity_wan_kw": to_float(row["real_hr_maxi_sply_capacity_wan_kw"]),
        "real_hr_peak_time": optional_time(row["real_hr_peak_time"]),
        "ingested_at": format_row_time(row, "created_at"),
    }


NATIONAL_SUPPLY_DEMAND = Dataset(
    id="national_supply_demand",
    label="全台供需",
    href="/data/power/supply-demand",
    api_path="/data/power/supply-demand",
    list_description="List persisted national supply-demand snapshots.",
    cadence=TEN_MINUTES,
    max_days=7,
    relation="raw_taipower_supply_demand_snapshot",
    time_column="observed_at",
    sort=("observed_at",),
    instant_columns=frozenset({"observed_at"}),
    list_columns=(
        "observed_at",
        "source_publish_time",
        "curr_load_wan_kw",
        "curr_util_rate_pct",
        "fore_maxi_sply_capacity_wan_kw",
        "fore_peak_dema_load_wan_kw",
        "fore_peak_resv_capacity_wan_kw",
        "fore_peak_resv_rate_pct",
        "fore_peak_resv_indicator",
        "fore_peak_hour_range",
        "yday_date",
        "yday_maxi_sply_capacity_wan_kw",
        "yday_peak_dema_load_wan_kw",
        "yday_peak_resv_capacity_wan_kw",
        "yday_peak_resv_rate_pct",
        "yday_peak_resv_indicator",
        "real_hr_maxi_sply_capacity_wan_kw",
        "real_hr_peak_time",
        "created_at",
    ),
    project=each(_national_item),
    status_policy=TrailingWindow(span=timedelta(hours=24)),
    gaps=GapPolicy(exact_instant=True),
    series=NATIONAL_SERIES,
)

REGIONAL_TABLE = "raw_taipower_regional_supply_demand_snapshot"


@dataclass(frozen=True, kw_only=True)
class SlotCompleteness(OneOf):
    """Keep rows whose 10-minute slot holds every region (`complete`) or fewer (`incomplete`)."""

    def clause(self, db: ExplorerDb, value: str) -> Clauses:
        self.validate(value)
        params: dict[str, Any] = {}
        placeholders = []
        for index, region in enumerate(REGIONAL_SUPPLY_DEMAND_REGIONS):
            name = f"expected_region_{index}"
            placeholders.append(f":{name}")
            params[name] = region
        params["expected_region_count"] = len(REGIONAL_SUPPLY_DEMAND_REGIONS)
        comparison = "=" if value == "complete" else "<"
        clause = (
            "(SELECT COUNT(DISTINCT completeness_row.region) "
            f"FROM {REGIONAL_TABLE} AS completeness_row "
            f"WHERE completeness_row.observed_at = {REGIONAL_TABLE}.observed_at "
            f"AND completeness_row.region IN ({', '.join(placeholders)})) "
            f"{comparison} :expected_region_count"
        )
        return [clause], params


def _regional_item(row: Row, missing_regions: list[str]) -> dict[str, Any]:
    return {
        "observed_at": format_row_time(row, "observed_at"),
        "region": row["region"],
        "source_time": format_row_time(row, "source_time"),
        "generation_mw": to_mw(row["generation_wan_kw"]),
        "generation_wan_kw": to_float(row["generation_wan_kw"]),
        "load_mw": to_mw(row["load_wan_kw"]),
        "load_wan_kw": to_float(row["load_wan_kw"]),
        "slot_complete": not missing_regions,
        "missing_regions": missing_regions,
        "ingested_at": format_row_time(row, "created_at"),
    }


def _regional_page(page: Page, rows: list[Row]) -> list[dict[str, Any]]:
    return [_regional_item(row, page.missing_members(row_time(row, "observed_at"))) for row in rows]


REGIONAL_SUPPLY_DEMAND = Dataset(
    id="regional_supply_demand",
    label="區域供需",
    href="/data/power/regional",
    api_path="/data/power/regional",
    list_description="List persisted regional supply-demand snapshots.",
    cadence=TEN_MINUTES,
    max_days=7,
    relation=REGIONAL_TABLE,
    time_column="observed_at",
    sort=("observed_at", "region"),
    instant_columns=frozenset({"observed_at"}),
    list_columns=(
        "observed_at",
        "region",
        "source_time",
        "generation_wan_kw",
        "load_wan_kw",
        "created_at",
    ),
    project=_regional_page,
    status_policy=LatestSlot(incomplete_href="/data/power/regional?completeness=incomplete"),
    filters=(
        OneOf(name="region", values=REGIONAL_SUPPLY_DEMAND_REGIONS),
        SlotCompleteness(name="completeness", values=COMPLETENESS_VALUES, in_series=False),
    ),
    gaps=GapPolicy(
        exact_instant=True,
        members=GapMembers(column="region", expected=lambda: REGIONAL_SUPPLY_DEMAND_REGIONS),
    ),
    series=REGIONAL_SERIES,
)


def _unit_item(row: Row) -> dict[str, Any]:
    return {
        "observed_at": format_row_time(row, "observed_at"),
        "unit_type": row["unit_type"],
        "unit_name": row["unit_name"],
        "source_time": format_row_time(row, "source_time"),
        "capacity_mw": to_float(row["capacity_mw"]),
        "net_generation_mw": to_float(row["net_generation_mw"]),
        "capacity_ratio_pct": to_float(row["capacity_ratio_pct"]),
        "remark": row["remark"],
        "ingested_at": format_row_time(row, "created_at"),
    }


UNIT_GENERATION = Dataset(
    id="unit_generation",
    label="機組發電",
    href="/data/power/units",
    api_path="/data/power/units",
    list_description="List persisted unit-generation snapshots.",
    cadence=TEN_MINUTES,
    max_days=7,
    relation="raw_taipower_unit_generation_snapshot",
    time_column="observed_at",
    sort=("observed_at", "unit_type", "unit_name"),
    instant_columns=frozenset({"observed_at"}),
    list_columns=(
        "observed_at",
        "unit_type",
        "unit_name",
        "source_time",
        "capacity_mw",
        "net_generation_mw",
        "capacity_ratio_pct",
        "remark",
        "created_at",
    ),
    project=each(_unit_item),
    status_policy=AlwaysComplete(),
    filters=(Exact(name="unit_type"), Exact(name="unit_name")),
    series=UNIT_GENERATION_SERIES,
)
