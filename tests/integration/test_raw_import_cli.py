"""The import command, run against a SQLite database and a local directory of raw responses."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError

from shiro_mlops.core import database_argument
from shiro_mlops.core.config import settings
from shiro_mlops.core.datetime_utils import taiwan_now
from shiro_mlops.raw_import import cli
from shiro_mlops.raw_import.importer import ImportReport
from shiro_mlops.raw_import.ingestion_tables import INGESTION_TABLES
from shiro_mlops.raw_import.ledger import ImportLedger
from shiro_mlops.raw_import.lock import Deadline, import_lock
from shiro_mlops.raw_import.status import (
    AttemptOutcome,
    LastImport,
    keep_last_import,
    read_last_import,
)
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from tests.raw_import_objects import (
    FORECAST_091,
    OBSERVATIONS,
    SOURCES,
    SUPPLY_DEMAND,
    T0,
    connection_lost_at_an_error,
    one_object_of_every_source,
    raw_object,
    refuse_last_import,
    refuse_rows,
)

EARLIER_FAILURE = LastImport(
    AttemptOutcome.FAILED, taiwan_now() - timedelta(days=1), "OperationalError"
)
EARLIER_COMPLETION = LastImport(AttemptOutcome.COMPLETED, EARLIER_FAILURE.ended_at, None)


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    for obj in one_object_of_every_source():
        LocalDirectoryDestination(tmp_path / "raw").put(obj)
    return tmp_path / "raw"


@pytest.fixture
def command(sqlite_engine: Engine, directory: Path) -> list[str]:
    return ["--database", str(sqlite_engine.url), "--mirror-dir", str(directory)]


def _imported(engine: Engine) -> list[str]:
    entries = ImportLedger(engine).entries_imported_after(None)
    return list(dict.fromkeys(entry.source_id for entry in entries))


def test_an_import_prints_each_source_and_exits_zero_when_all_are_verified(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(command) == 0

    printed = capsys.readouterr().out
    for source_id in SOURCES:
        assert f"{source_id}: verified" in printed
    assert "imported 1, unparseable 0" in printed
    assert "slots 2026-12-20 09:00:00+08:00 to 2026-12-20 09:00:00+08:00" in printed
    assert "with warnings 1" in printed


def test_rows_the_database_refuses_exit_non_zero_naming_their_object(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = one_object_of_every_source()[0]
    refuse_rows(monkeypatch, refused)

    assert cli.main(command) == 1

    printed = capsys.readouterr().out
    assert f"{SUPPLY_DEMAND}: inconsistent" in printed
    assert f"write_failed: cannot write the rows of {refused.key}" in printed
    assert printed.count(": verified") == 5


def test_the_default_directory_is_under_data_dir(
    sqlite_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    for obj in one_object_of_every_source():
        LocalDirectoryDestination(tmp_path / "raw-responses").put(obj)

    assert cli.main(["--database", str(sqlite_engine.url)]) == 0


def test_an_offline_import_exits_non_zero(
    command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*command, "--offline"]) == 1

    assert f"{SUPPLY_DEMAND}: unreachable" in capsys.readouterr().out


def test_a_rebuild_without_confirmation_prints_its_target_and_empties_nothing(
    command: list[str], sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(command)
    before = ImportLedger(sqlite_engine).entries_imported_after(None)
    capsys.readouterr()

    assert cli.main([*command, "--rebuild"]) == 1

    printed = capsys.readouterr().out
    assert str(sqlite_engine.url) in printed
    assert all(table in printed for table in INGESTION_TABLES)
    assert "--confirm-rebuild" in printed
    assert ImportLedger(sqlite_engine).entries_imported_after(None) == before


def test_a_confirmed_rebuild_prints_the_same_target_and_imports_again(
    command: list[str], sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(command)
    before = ImportLedger(sqlite_engine).latest_import_time()
    capsys.readouterr()

    assert cli.main([*command, "--rebuild", "--confirm-rebuild"]) == 0

    printed = capsys.readouterr().out
    assert all(table in printed for table in INGESTION_TABLES)
    assert ImportLedger(sqlite_engine).latest_import_time() > before


def test_confirming_without_asking_for_a_rebuild_empties_nothing(
    command: list[str], sqlite_engine: Engine
) -> None:
    cli.main(command)
    before = ImportLedger(sqlite_engine).entries_imported_after(None)

    assert cli.main([*command, "--confirm-rebuild"]) == 0

    assert ImportLedger(sqlite_engine).entries_imported_after(None) == before


def test_the_database_password_is_never_printed(capsys: pytest.CaptureFixture[str]) -> None:
    uri = "postgresql+psycopg2://operator:s3cr3t@db.invalid/shiro?password=s3cr3t"

    assert cli.main(["--database", uri, "--rebuild"]) == 1

    printed = capsys.readouterr()
    assert "operator:***@db.invalid/shiro" in printed.out
    assert "s3cr3t" not in printed.out + printed.err


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql//operator:s3cr3t@db/shiro",
        "postgresql+psycopg2://operator:pa@ss:s3cr3t@127.0.0.1/shiro",
        "postgresql+psycopg2://operator:pa@s3cr3t@127.0.0.1/shiro",
        "postgresql+psycopg2://operator:pa@ss/s3cr3t@127.0.0.1/shiro",
    ],
    ids=[
        "no scheme",
        "unescaped @ and : in the password",
        "unescaped @ in the password",
        "unescaped @ and / in the password",
    ],
)
def test_a_malformed_database_uri_is_a_usage_error_that_does_not_quote_it(
    uri: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--database", uri, "--rebuild"])

    printed = capsys.readouterr()
    assert exit_info.value.code == 2
    assert "s3cr3t" not in printed.out + printed.err


def test_an_empty_database_option_never_falls_back_to_the_configured_database() -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--database", "", "--rebuild", "--confirm-rebuild"])

    assert exit_info.value.code == 2


def test_priority_sources_are_rebuilt_first_in_the_given_order(
    command: list[str], sqlite_engine: Engine
) -> None:
    order = ["--priority", FORECAST_091, "--priority", OBSERVATIONS]

    assert cli.main([*command, "--rebuild", "--confirm-rebuild", *order]) == 0

    rest = [source_id for source_id in SOURCES if source_id not in {FORECAST_091, OBSERVATIONS}]
    assert _imported(sqlite_engine) == [FORECAST_091, OBSERVATIONS, *rest]


def test_an_unknown_priority_source_is_a_usage_error_naming_the_known_ones(
    command: list[str], sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli.main([*command, "--rebuild", "--confirm-rebuild", "--priority", "nonsense"])

    assert exit_info.value.code == 2
    printed = capsys.readouterr().err
    assert all(source_id in printed for source_id in SOURCES)
    assert _imported(sqlite_engine) == []


def test_a_bucket_without_its_key_exits_non_zero_naming_the_variable(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "bucket")
    monkeypatch.setattr(settings, "DATA_AWS_ACCESS_KEY_ID", "AKIADATALAYER")

    assert cli.main(command) == 1

    printed = capsys.readouterr().err
    assert "DATA_AWS_SECRET_ACCESS_KEY" in printed and "AKIADATALAYER" not in printed


def test_unparseable_objects_are_parsed_again_only_with_the_option(
    command: list[str], directory: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = raw_object(OBSERVATIONS, T0.replace(minute=30), b"<html></html>")
    LocalDirectoryDestination(directory).put(broken)
    assert cli.main(command) == 0
    capsys.readouterr()

    cli.main(command)
    assert "unparseable 0 (ledger total 1)" in capsys.readouterr().out
    cli.main([*command, "--reparse"])
    assert "unparseable 1 (ledger total 1)" in capsys.readouterr().out


def test_not_getting_the_lock_exits_non_zero(
    command: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        cli, "import_raw_responses", lambda *_, **__: ImportReport(lock_acquired=False, sources=())
    )

    assert cli.main([*command, "--time-limit-seconds", "5"]) == 1

    assert "Lock not acquired" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("options", "exit_code"),
    [([], 0), (["--offline"], 1), (["--rebuild", "--confirm-rebuild"], 0)],
    ids=["verified", "offline", "rebuild"],
)
def test_a_completed_import_replaces_the_record_of_a_failed_one(
    command: list[str], sqlite_engine: Engine, options: list[str], exit_code: int
) -> None:
    """Unverified sources do not make it a failure: every source was judged."""
    keep_last_import(sqlite_engine, EARLIER_FAILURE)
    started = taiwan_now()

    assert cli.main([*command, *options]) == exit_code

    last = read_last_import(sqlite_engine)
    assert last is not None
    assert (last.outcome, last.error) == (AttemptOutcome.COMPLETED, None)
    assert started <= last.ended_at <= taiwan_now()


def test_a_missing_key_is_recorded_as_a_failure_naming_the_variable(
    command: list[str], sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli.main(command)
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "bucket")
    monkeypatch.setattr(settings, "DATA_AWS_ACCESS_KEY_ID", "AKIADATALAYER")
    started = taiwan_now()

    assert cli.main(command) == 1

    last = read_last_import(sqlite_engine)
    assert last is not None and last.error is not None
    assert last.outcome is AttemptOutcome.FAILED
    assert started <= last.ended_at <= taiwan_now()
    assert "DATA_AWS_SECRET_ACCESS_KEY" in last.error and "AKIADATALAYER" not in last.error


def test_a_database_lost_midway_is_recorded_by_its_kind_alone_and_still_raised(
    command: list[str], sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(database_argument, "get_timescale_engine", lambda _: sqlite_engine)
    refuse_rows(monkeypatch, one_object_of_every_source()[2])

    with connection_lost_at_an_error(sqlite_engine), pytest.raises(IntegrityError) as raised:
        cli.main(command)

    assert "s3cr3t value" in str(raised.value)
    last = read_last_import(sqlite_engine)
    assert last is not None
    assert (last.outcome, last.error) == (AttemptOutcome.FAILED, "IntegrityError")


@pytest.mark.parametrize(
    "earlier", [EARLIER_FAILURE, EARLIER_COMPLETION], ids=["failed", "completed"]
)
@pytest.mark.parametrize(
    ("options", "exit_code"),
    [(["--rebuild"], 1), (["--rebuild", "--confirm-rebuild"], 1), (["--priority", "nonsense"], 2)],
    ids=["not confirmed", "refused", "usage error"],
)
def test_a_command_that_imports_nothing_leaves_the_record_alone(
    sqlite_engine: Engine, tmp_path: Path, options: list[str], exit_code: int, earlier: LastImport
) -> None:
    """The empty directory holds nothing to rebuild from."""
    keep_last_import(sqlite_engine, earlier)
    (tmp_path / "empty").mkdir()
    arguments = ["--database", str(sqlite_engine.url), "--mirror-dir", str(tmp_path / "empty")]

    try:
        code = cli.main([*arguments, *options])
    except SystemExit as exit_info:
        code = exit_info.code

    assert code == exit_code
    assert read_last_import(sqlite_engine) == earlier


@pytest.mark.parametrize(
    "earlier", [EARLIER_FAILURE, EARLIER_COMPLETION], ids=["failed", "completed"]
)
def test_a_command_without_the_lock_leaves_the_record_alone(
    command: list[str], sqlite_engine: Engine, earlier: LastImport
) -> None:
    """The import that holds the lock records its own end."""
    keep_last_import(sqlite_engine, earlier)

    with import_lock(sqlite_engine, Deadline(lambda: 0, None), pytest.fail):
        assert cli.main([*command, "--time-limit-seconds", "0.01"]) == 1

    assert read_last_import(sqlite_engine) == earlier


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]


def test_a_record_that_cannot_be_written_changes_no_exit_code_and_warns_once(
    command: list[str],
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    refuse_last_import(sqlite_engine)

    assert cli.main(command) == 0

    assert _warnings(caplog) == ["Cannot record how the import ended: IntegrityError"]
    caplog.clear()
    monkeypatch.setattr(settings, "RAW_RESPONSES_S3_BUCKET", "bucket")
    capsys.readouterr()

    assert cli.main(command) == 1

    assert _warnings(caplog) == ["Cannot record how the import ended: IntegrityError"]
    assert "DATA_AWS_ACCESS_KEY_ID" in capsys.readouterr().err
    assert read_last_import(sqlite_engine) is None


def test_an_unreachable_database_raises_its_own_error_and_warns_without_the_password(
    directory: Path, caplog: pytest.LogCaptureFixture
) -> None:
    uri = "postgresql+psycopg2://operator:s3cr3t@127.0.0.1:1/shiro"

    with pytest.raises(OperationalError, match="127.0.0.1"):
        cli.main(["--database", uri, "--mirror-dir", str(directory)])

    assert _warnings(caplog) == ["Cannot record how the import ended: OperationalError"]
