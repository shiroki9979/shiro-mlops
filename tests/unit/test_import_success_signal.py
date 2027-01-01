"""Which imports send the success signal (ADR-0021 §2.9), through both of the import's entries."""

import logging
from datetime import timedelta
from pathlib import Path

import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

from shiro_mlops.core import success_signals
from shiro_mlops.core.config import Settings, settings
from shiro_mlops.raw_import import cli
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.object_sources import OfflineMirror
from shiro_mlops.raw_import.run_start import RunStartImport, import_at_run_start
from shiro_mlops.raw_import.status import AttemptOutcome
from shiro_mlops.raw_import.success_report import is_same_database
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from tests.cloudwatch_fakes import FakeCloudWatch
from tests.raw_import_objects import (
    OBSERVATIONS,
    SUPPLY_DEMAND,
    T0,
    FakeObjects,
    objects_holding,
    one_object_of_every_source,
    refuse_rows,
)
from tests.run_start_imports import Waiting
from tests.success_signal_fakes import enable_signals, replace_cloudwatch

ONE_SIGNAL = ["ImportSucceeded"]
REAL_CLIENT = success_signals.cloudwatch_client
"""No test sets the data layer's key, so building this client fails before it reaches AWS."""


def _configure_database(monkeypatch: pytest.MonkeyPatch, uri: str) -> None:
    monkeypatch.setattr(Settings, "timescale_uri", property(lambda _: uri))


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, sqlite_engine: Engine) -> Engine:
    """The host's stack: it imports from S3 into the database its settings name."""
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "raw-responses-bucket")
    _configure_database(monkeypatch, sqlite_engine.url.render_as_string(hide_password=False))
    return sqlite_engine


@pytest.fixture
def cloudwatch(monkeypatch: pytest.MonkeyPatch) -> FakeCloudWatch:
    return enable_signals(monkeypatch)


@pytest.fixture
def objects() -> FakeObjects:
    return objects_holding(one_object_of_every_source())


def _import(
    engine: Engine,
    objects: FakeObjects,
    *,
    time_limit: timedelta | None = None,
    waiting: Waiting | None = None,
) -> RunStartImport:
    waiting = waiting or Waiting()
    return import_at_run_start(
        engine,
        reads=[SUPPLY_DEMAND],
        full_comparison_day=None,
        time_limit=time_limit,
        objects=objects,
        sleep=waiting.sleep,
        monotonic=waiting.monotonic,
    )


def test_an_import_that_verifies_every_source_sends_one_signal(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    assert _import(host, objects).unverified() == ()

    assert cloudwatch.metrics_sent == ONE_SIGNAL


def test_the_import_command_sends_one_signal_too(
    host: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloudwatch: FakeCloudWatch
) -> None:
    """Naming the configured database, with the login it has, is still this stack's database."""
    _command_reads(monkeypatch, objects_holding(one_object_of_every_source()))

    assert cli.main(["--database", str(host.url), "--mirror-dir", str(tmp_path)]) == 0

    assert cloudwatch.metrics_sent == ONE_SIGNAL


def _command_reads(monkeypatch: pytest.MonkeyPatch, objects: object) -> None:
    monkeypatch.setattr(cli, "object_source_from_settings", lambda *_, **__: objects)


def test_every_import_sends_its_own_signal(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    _import(host, objects)
    _import(host, objects)

    assert cloudwatch.metrics_sent == ONE_SIGNAL * 2


def test_a_retry_that_recovers_sends_one_signal(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    objects.failing_listings.add(SUPPLY_DEMAND)
    waiting = Waiting(then=lambda _: objects.failing_listings.clear())

    imported = _import(host, objects, waiting=waiting)

    assert len(imported.attempts) == 2
    assert cloudwatch.metrics_sent == ONE_SIGNAL


def test_with_the_switch_off_an_import_builds_no_client(
    host: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloudwatch = replace_cloudwatch(monkeypatch)

    assert _import(host, objects).unverified() == ()

    assert (cloudwatch.clients_built, cloudwatch.requests) == (0, [])


def test_an_unreachable_source_the_operation_does_not_read_keeps_the_signal_back(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    objects.failing_listings.add(OBSERVATIONS)

    assert _import(host, objects).unverified() == ()

    assert cloudwatch.metrics_sent == []


def test_an_inconsistent_source_keeps_the_signal_back(
    host: Engine,
    objects: FakeObjects,
    monkeypatch: pytest.MonkeyPatch,
    cloudwatch: FakeCloudWatch,
) -> None:
    [refused] = [obj for obj in one_object_of_every_source() if obj.metadata.source == OBSERVATIONS]
    refuse_rows(monkeypatch, refused)

    _import(host, objects)

    assert cloudwatch.metrics_sent == []


def test_an_import_its_time_limit_stops_sends_nothing(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    waiting = Waiting()
    objects.before_read = lambda _: waiting.sleep(20)

    imported = _import(host, objects, time_limit=timedelta(seconds=30), waiting=waiting)

    assert "time_limit" in str(imported.unverified([OBSERVATIONS])[0])
    assert cloudwatch.metrics_sent == []


def test_an_import_without_the_lock_sends_nothing(
    host: Engine, objects: FakeObjects, cloudwatch: FakeCloudWatch
) -> None:
    _import(host, objects)
    cloudwatch.requests.clear()
    other = create_engine(host.url)
    with import_lock(other, Deadline.starting_now(None, lambda: 0.0), lambda _: None) as held:
        assert held is not None
        imported = _import(host, objects, time_limit=timedelta(seconds=5))
    other.dispose()

    assert imported.outcome is AttemptOutcome.LOCK_NOT_ACQUIRED
    assert cloudwatch.metrics_sent == []


def test_importing_from_a_local_directory_as_the_original_sends_nothing(
    host: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloudwatch: FakeCloudWatch
) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "")
    for obj in one_object_of_every_source():
        LocalDirectoryDestination(tmp_path).put(obj)

    assert cli.main(["--mirror-dir", str(tmp_path)]) == 0

    assert cloudwatch.metrics_sent == []


def test_importing_offline_sends_nothing(
    host: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloudwatch: FakeCloudWatch
) -> None:
    for obj in one_object_of_every_source():
        LocalDirectoryDestination(tmp_path).put(obj)
    _command_reads(monkeypatch, OfflineMirror(tmp_path))

    assert cli.main(["--offline"]) == 1

    assert cloudwatch.metrics_sent == []


@pytest.mark.parametrize(
    "configured",
    [
        "sqlite:////somewhere/else.db",
        "postgresql+psycopg2://postgres:secret@localhost:5432/shiro_timeseries",
    ],
)
def test_importing_into_another_database_sends_nothing(
    configured: str,
    host: Engine,
    tmp_path: Path,
    objects: FakeObjects,
    monkeypatch: pytest.MonkeyPatch,
    cloudwatch: FakeCloudWatch,
) -> None:
    """A rehearsal or a side-by-side check must not pass for the host."""
    _command_reads(monkeypatch, objects)
    _configure_database(monkeypatch, configured)

    assert cli.main(["--database", str(host.url), "--mirror-dir", str(tmp_path)]) == 0

    assert cloudwatch.metrics_sent == []


@pytest.mark.parametrize(
    "target",
    [
        "postgresql+psycopg2://postgres:secret@localhost:5432/rehearsal",
        "postgresql+psycopg2://postgres:secret@localhost:5433/shiro_timeseries",
        "postgresql+psycopg2://postgres:secret@rehearsal:5432/shiro_timeseries",
        "postgresql+psycopg2://postgres:secret@localhost:5432/shiro_timeseries?host=rehearsal",
    ],
    ids=["database", "port", "host", "host in the query"],
)
def test_another_address_on_the_same_server_is_another_database(target: str) -> None:
    configured = make_url("postgresql+psycopg2://postgres:secret@localhost:5432/shiro_timeseries")

    assert not is_same_database(make_url(target), configured)
    assert is_same_database(configured.set(username="operator", password="other"), configured)


@pytest.mark.parametrize("reason", ["refused", "no key"])
def test_a_signal_that_cannot_be_sent_changes_nothing_but_a_warning(
    reason: str,
    host: Engine,
    objects: FakeObjects,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cloudwatch: FakeCloudWatch,
) -> None:
    _import(host, objects)
    sent = _import(host, objects)
    if reason == "refused":
        cloudwatch.error = EndpointConnectionError(endpoint_url="https://aws.invalid")
    else:
        monkeypatch.setattr(success_signals, "cloudwatch_client", REAL_CLIENT)
    caplog.clear()

    unsent = _import(host, objects)

    assert unsent.attempts == sent.attempts
    assert unsent.unverified() == sent.unverified() == ()
    [warning] = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert "ImportSucceeded was not sent" in warning.getMessage()


def test_sending_takes_no_longer_than_the_import_has_left(
    host: Engine, objects: FakeObjects, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[float] = []
    monkeypatch.setattr(
        "shiro_mlops.raw_import.success_report.send_success_signal",
        lambda *_, time_limit_seconds: limits.append(time_limit_seconds),
    )
    waiting = Waiting()
    _import(host, objects, time_limit=timedelta(minutes=5), waiting=waiting)
    objects.add(*one_object_of_every_source(T0 + timedelta(minutes=10)))
    objects.before_read = lambda _: waiting.sleep(1)

    _import(host, objects, time_limit=timedelta(seconds=9), waiting=waiting)
    _import(host, objects, waiting=waiting)

    assert limits == [10.0, 3.0, 10.0]
