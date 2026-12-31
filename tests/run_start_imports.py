"""Importing at the start of a Dagster run, with fake objects and fake waiting."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.pipelines import run_start_import
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_import.object_sources import MirrorWriteError
from shiro_mlops.raw_import.run_start import import_at_run_start
from tests.raw_import_objects import LOCATIONS, SOURCES, T0, FakeObjects, supply_demand

NOT_VERIFIED = ("unreachable", "inconsistent")
"""The two ways a source fails; an operation reacts to both alike and names them apart."""


@dataclass
class Waiting:
    """A sleep that moves the monotonic clock and may change the world while it waits."""

    seconds: float = 0.0
    waits: list[float] = field(default_factory=list)
    then: Callable[[int], None] = lambda count: None

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.seconds += seconds
        self.then(len(self.waits))

    def monotonic(self) -> float:
        return self.seconds


@dataclass
class ImportingStack:
    """A stack that imports from ``objects``; every run's import goes through ``waiting``."""

    objects: FakeObjects = field(default_factory=FakeObjects)
    waiting: Waiting = field(default_factory=Waiting)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, engine: Engine, **options: Any) -> Any:
        self.calls.append(options)
        return import_at_run_start(
            engine,
            objects=self.objects,
            sleep=self.waiting.sleep,
            monotonic=self.waiting.monotonic,
            **options,
        )

    def break_down(self) -> None:
        """Make the next imports unable to run, as with a full disk under the mirror."""

        def disk_full(listed: object) -> None:
            raise MirrorWriteError("cannot keep the object in the mirror")

        self.objects.add(supply_demand(T0 + timedelta(days=1)))
        self.objects.before_read = disk_full

    def fail(self, engine: Engine, source_id: str, how: str) -> None:
        """Make the next imports leave ``source_id`` in the state ``how`` names."""
        if how == "unreachable":
            self.objects.failing_listings.add(source_id)
            return
        import_raw_responses(engine, self.objects, locations=LOCATIONS, full_comparison=True)
        self.objects.overwrite(source_id)


def enable_importing(
    monkeypatch: pytest.MonkeyPatch, caller: ModuleType = run_start_import
) -> ImportingStack:
    """Importing enabled, from objects the test adds; nothing reaches S3 and nothing waits.

    ``caller`` is the module whose imports go through the stack: the Dagster runs' by default.
    """
    stack = ImportingStack()
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")
    monkeypatch.setattr(caller, "import_at_run_start", stack)
    return stack


def states(metadata: dict[str, Any]) -> dict[str, str]:
    """Each source's import state in a run's metadata, given as plain values."""
    found = {source["source_id"]: source["state"] for source in metadata["raw_import_sources"]}
    assert list(found) == list(SOURCES)
    return found
