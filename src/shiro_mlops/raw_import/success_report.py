"""Which imports count as the on-prem host importing successfully (ADR-0021 §2.9).

The importer reports every import that ran under the lock here, so no caller decides for itself
whether its import is one the alarm should hear about.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.engine import URL, make_url

from shiro_mlops.core.config import settings
from shiro_mlops.core.success_signals import (
    TIME_LIMIT_SECONDS,
    SuccessSignal,
    send_success_signal,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from shiro_mlops.raw_import.importer import ImportReport
    from shiro_mlops.raw_import.lock import Deadline
    from shiro_mlops.raw_import.object_sources import ObjectSource


def report_import(
    engine: Engine, objects: ObjectSource, report: ImportReport, deadline: Deadline
) -> None:
    """Signal the import's success if it verified every source, from S3, into this stack's database.

    An import stopped by its time limit has not verified every source, and a rehearsal into
    a database given by ``--database`` must not pass for the host. One that changes ``TIMESCALE_*``
    instead changes which database is this stack's, so it must also turn the switch off
    (docs/reference/dagster-schedules.md). Sending takes no longer than what is left before
    ``deadline``.
    """
    from_s3 = settings.raw_import_enabled and not objects.offline
    if (
        report.all_verified
        and from_s3
        and is_same_database(engine.url, make_url(settings.timescale_uri))
    ):
        send_success_signal(
            settings,
            SuccessSignal.RAW_IMPORT,
            time_limit_seconds=deadline.wait_seconds(TIME_LIMIT_SECONDS),
        )


def is_same_database(one: URL, other: URL) -> bool:
    """Compare the addresses alone, not the driver or the login.

    A query belongs to the address: ``?host=`` replaces the URL's own host.
    """
    return _address(one) == _address(other)


def _address(url: URL) -> tuple[object, ...]:
    return url.host, url.port, url.database, url.query
