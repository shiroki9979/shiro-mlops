"""The audit: how many objects the rows give, and everything that would stop their upload.

Whether the switch to importing from S3 may go ahead is judged by ``Audit.passed`` too: a row of
any item would be lost or changed once the ingestion tables are emptied and imported again.
"""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property

from sqlalchemy.engine import Connection

from shiro_mlops.raw_backfill.rebuild import AuditItem, Problem, RebuiltObject, rebuild_objects
from shiro_mlops.raw_responses.sources import load_sources

_EVERY_OBJECT = (AuditItem.KEY_COLLISION, AuditItem.UNUSABLE_PAYLOAD, AuditItem.UNUSABLE_TIME)
_FORECAST_ROWS = (
    AuditItem.RESPONSE_WITHOUT_ROWS,
    AuditItem.FORECAST_ROW_WITHOUT_RELEASE,
    AuditItem.FORECAST_ROW_FROM_EARLIER_RESPONSE,
    AuditItem.FORECAST_ROW_ADDED_LATER,
)
CHECKS: Mapping[str, tuple[AuditItem, ...]] = {
    "taipower_supply_demand": _EVERY_OBJECT,
    "taipower_regional_supply_demand": (
        *_EVERY_OBJECT,
        AuditItem.REGIONAL_SLOT_MIXED_CREATED_AT,
        AuditItem.REGIONAL_SLOT_MIXED_SOURCE_TIME,
    ),
    "taipower_unit_generation": (
        *_EVERY_OBJECT,
        AuditItem.UNIT_ROW_FROM_EARLIER_RESPONSE,
        AuditItem.UNIT_ROW_ADDED_LATER,
        AuditItem.UNIT_SLOT_WITHOUT_HEADER,
    ),
    "cwa_observation": (
        *_EVERY_OBJECT,
        AuditItem.RESPONSE_WITHOUT_ROWS,
        AuditItem.OBSERVATION_WITHOUT_BATCH,
    ),
    "cwa_forecast_f_d0047_089": (*_EVERY_OBJECT, *_FORECAST_ROWS),
    "cwa_forecast_f_d0047_091": (*_EVERY_OBJECT, *_FORECAST_ROWS),
}
"""The items checked for each source."""


@dataclass(frozen=True)
class AuditedObject:
    """What is kept of one object: enough to compare it with a destination, not its content."""

    key: str
    source_id: str
    content_sha256: str
    size: int
    still_refetched: bool


@dataclass(frozen=True)
class Audit:
    """The objects the source database gives, and every problem found in its rows.

    ``size`` of an object is that of its gzip body, as it is stored.
    """

    objects: tuple[AuditedObject, ...]
    problems: tuple[Problem, ...]

    @property
    def passed(self) -> bool:
        return not self.problems

    @property
    def object_counts(self) -> dict[str, int]:
        """The number of objects of every source of the source list."""
        found = Counter(obj.source_id for obj in self.objects)
        return {source_id: found[source_id] for source_id in load_sources()}

    @cached_property
    def counts(self) -> dict[tuple[str, AuditItem], int]:
        """The number of problems of every source and item checked, zeros included.

        A problem found is counted whether or not ``CHECKS`` lists it, so none fails the audit
        unseen.
        """
        checked = {(source_id, item): 0 for source_id, items in CHECKS.items() for item in items}
        found = Counter((problem.source_id, problem.item) for problem in self.problems)
        return {**checked, **found}


def audit_rows(conn: Connection) -> Audit:
    """Rebuild every object once, keeping none of their content."""
    objects: list[AuditedObject] = []
    problems: list[Problem] = []
    first_row_of: dict[str, str] = {}
    for item in rebuild_objects(conn):
        if isinstance(item, Problem):
            problems.append(item)
            continue
        objects.append(_audited(item))
        first = first_row_of.setdefault(item.obj.key, item.row)
        if first != item.row:
            problems.append(
                Problem(
                    AuditItem.KEY_COLLISION,
                    item.obj.metadata.source,
                    item.row,
                    f"fetched at the same time as {first}",
                )
            )
    return Audit(tuple(objects), tuple(problems))


def _audited(item: RebuiltObject) -> AuditedObject:
    metadata = item.obj.metadata
    return AuditedObject(
        item.obj.key,
        metadata.source,
        metadata.content_sha256,
        len(item.obj.body),
        item.still_refetched,
    )
