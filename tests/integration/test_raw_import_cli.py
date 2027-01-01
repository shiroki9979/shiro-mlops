"""The import command, run against a SQLite database and a local directory of raw responses."""

from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.core.config import settings
from shiro_mlops.raw_import import cli
from shiro_mlops.raw_import.importer import ImportReport
from shiro_mlops.raw_import.ingestion_tables import INGESTION_TABLES
from shiro_mlops.raw_import.ledger import ImportLedger
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from tests.raw_import_objects import (
    FORECAST_091,
    OBSERVATIONS,
    SOURCES,
    SUPPLY_DEMAND,
    T0,
    one_object_of_every_source,
    raw_object,
    refuse_rows,
)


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
