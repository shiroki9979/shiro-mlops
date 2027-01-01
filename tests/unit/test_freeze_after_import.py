"""The freeze command imports first and refuses unverified sources (ADR-0021 §2.5).

The import is the real one, at the start of the run, from objects in memory.
"""

import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops import freeze as freeze_module
from shiro_mlops.core.config import settings
from shiro_mlops.core.schema_migrations import MIGRATIONS
from shiro_mlops.freeze import (
    FROZEN_SOURCES,
    FreezeSchemaError,
    freeze_after_import,
    main,
    open_freeze_regional_supply_demand,
    read_freeze_manifest,
)
from shiro_mlops.raw_import.run_start import RETRY_WAIT_SECONDS
from shiro_mlops.raw_import.status import read_import_records
from tests.import_states import EVERY_STATE, record_states
from tests.raw_import_objects import (
    FORECAST_089,
    FORECAST_091,
    OBSERVATIONS,
    REGIONS,
    SUPPLY_DEMAND,
    UNITS,
    one_object_of_every_source,
)
from tests.run_start_imports import NOT_VERIFIED, ImportingStack, enable_importing


@pytest.fixture
def checkout(tmp_path: Path, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The host's main checkout, as the working directory, over an empty database."""
    directory = tmp_path / "host"
    identity = ("-c", "user.name=Host", "-c", "user.email=host@example.com")
    for arguments in (
        ("init", "-q", "--initial-branch=main"),
        (*identity, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init"),
    ):
        directory.mkdir(exist_ok=True)
        subprocess.run(["git", *arguments], cwd=directory, check=True)
    monkeypatch.chdir(directory)
    monkeypatch.setattr(settings, "DATA_DIR", Path("data"))
    connect = freeze_module.get_timescale_engine
    monkeypatch.setattr(
        freeze_module,
        "get_timescale_engine",
        lambda uri=None: sqlite_engine if uri is None else connect(uri=uri),
    )
    return directory


@pytest.fixture
def stack(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> ImportingStack:
    """Importing enabled, with one object of every source to import."""
    stack = enable_importing(monkeypatch, caller=freeze_module)
    stack.objects.add(*one_object_of_every_source())
    return stack


def _files(checkout: Path) -> list[Path]:
    return sorted((checkout / "data" / "lab" / "freezes").glob("*"))


def _frozen(checkout: Path) -> Path:
    [freeze] = [path for path in _files(checkout) if path.suffix == ".sqlite"]
    return freeze


@pytest.mark.parametrize("arguments", [[], ["--allow-unverified"]])
def test_a_verified_import_is_in_the_freeze_which_is_not_marked(
    checkout: Path,
    stack: ImportingStack,
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(arguments) == 0

    frozen = _frozen(checkout)
    manifest = read_freeze_manifest(frozen)
    assert manifest.row_counts["raw_taipower_regional_supply_demand_snapshot"] == 2
    assert manifest.unverified_sources == {}
    assert capsys.readouterr().err == ""
    assert stack.waiting.waits == []


@pytest.mark.parametrize("how", NOT_VERIFIED)
@pytest.mark.parametrize("source_id", [REGIONS, OBSERVATIONS, FORECAST_089, FORECAST_091])
def test_an_unverified_source_the_freeze_reads_is_refused_and_no_file_is_written(
    checkout: Path,
    stack: ImportingStack,
    sqlite_engine: Engine,
    source_id: str,
    how: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stack.fail(sqlite_engine, source_id, how)

    assert main([]) == 1

    assert _files(checkout) == []
    printed = capsys.readouterr()
    assert printed.out == ""
    [unverified] = [line for line in printed.err.splitlines() if line.startswith("- ")]
    assert unverified.startswith(f"- {source_id}: {how} (")
    assert "--allow-unverified" in printed.err


@pytest.mark.parametrize("how", NOT_VERIFIED)
@pytest.mark.parametrize("source_id", [SUPPLY_DEMAND, UNITS])
def test_a_source_the_freeze_does_not_read_never_blocks_or_marks_it(
    checkout: Path, stack: ImportingStack, sqlite_engine: Engine, source_id: str, how: str
) -> None:
    stack.fail(sqlite_engine, source_id, how)

    assert main([]) == 0

    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {}
    status = read_import_records(sqlite_engine)[source_id].status
    assert status is not None
    assert status.state.value == how


def test_the_flag_freezes_what_is_committed_and_names_the_unverified_sources(
    checkout: Path,
    stack: ImportingStack,
    sqlite_engine: Engine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stack.fail(sqlite_engine, OBSERVATIONS, "inconsistent")
    stack.fail(sqlite_engine, FORECAST_091, "unreachable")

    assert main(["--allow-unverified"]) == 0

    frozen = _frozen(checkout)
    unverified = {OBSERVATIONS: "inconsistent", FORECAST_091: "unreachable"}
    assert read_freeze_manifest(frozen).unverified_sources == unverified
    [warning] = capsys.readouterr().err.splitlines()
    assert warning.startswith("WARNING: this freeze is unverified")
    assert open_freeze_regional_supply_demand(frozen).fetch(datetime(2026, 12, 20, 9, 0))


def test_an_unreachable_source_is_retried_before_refusing_and_frozen_once_it_answers(
    checkout: Path, stack: ImportingStack
) -> None:
    stack.objects.failing_listings.add(REGIONS)
    stack.waiting.then = lambda _: stack.objects.failing_listings.clear()

    assert main([]) == 0

    assert stack.waiting.waits == [RETRY_WAIT_SECONDS[0]]
    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {}


def test_an_import_that_cannot_run_is_refused_and_marked_as_such_by_the_flag(
    checkout: Path, stack: ImportingStack, capsys: pytest.CaptureFixture[str]
) -> None:
    stack.break_down()

    assert main([]) == 1
    assert "import_failed (" in (printed := capsys.readouterr().err)
    assert "DATA_AWS_ACCESS_KEY_ID" in printed
    assert _files(checkout) == []

    assert main(["--allow-unverified"]) == 0
    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == dict.fromkeys(
        FROZEN_SOURCES, "import_failed"
    )


@pytest.mark.parametrize("how", ["database", "mirror"])
def test_a_source_read_that_cannot_be_written_is_refused_and_marked_inconsistent_by_the_flag(
    checkout: Path,
    stack: ImportingStack,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if how == "database":
        stack.refuse(monkeypatch, REGIONS)
    else:
        stack.objects.unkeepable = {key for key in stack.objects.objects if REGIONS in key}

    assert main([]) == 1
    [unverified] = [line for line in capsys.readouterr().err.splitlines() if line.startswith("- ")]
    assert unverified.startswith(f"- {REGIONS}: inconsistent (write_failed: ")
    assert _files(checkout) == []

    assert main(["--allow-unverified"]) == 0
    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {REGIONS: "inconsistent"}


@pytest.mark.parametrize("source_id", [SUPPLY_DEMAND, UNITS])
def test_a_source_not_read_that_cannot_be_written_never_blocks_or_marks_the_freeze(
    checkout: Path, stack: ImportingStack, monkeypatch: pytest.MonkeyPatch, source_id: str
) -> None:
    stack.refuse(monkeypatch, source_id)

    assert main([]) == 0

    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {}


def test_the_mirror_is_the_main_checkouts_even_from_a_linked_worktree(
    checkout: Path, stack: ImportingStack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "worktree", "add", "-q", str(worktree)], cwd=checkout, check=True)
    monkeypatch.chdir(worktree)

    assert main([]) == 0

    [call] = stack.calls
    assert call["mirror_directory"] == checkout / "data" / "raw-responses"
    assert _frozen(checkout)


def _ticking(start: datetime) -> Callable[[], datetime]:
    """A clock an hour later each time it is read."""
    readings = iter(start + timedelta(hours=hour) for hour in range(100))
    return lambda: next(readings)


def test_the_day_is_the_one_the_import_starts_on_and_the_freeze_instant_follows_the_import(
    checkout: Path, stack: ImportingStack, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _ticking(datetime(2026, 12, 20, 23, 30))
    ended: list[datetime] = []

    def importing(engine: Engine, **options: object) -> object:
        imported = stack(engine, **options)
        ended.append(clock())
        return imported

    monkeypatch.setattr(freeze_module, "import_at_run_start", importing)

    frozen = freeze_after_import(
        sqlite_engine,
        checkout / "freezes",
        git_revision="0" * 40,
        mirror_directory=checkout / "mirror",
        clock=clock,
    )

    [call] = stack.calls
    assert call["full_comparison_day"] == datetime(2026, 12, 20).date()
    assert "time_limit" not in call
    assert call["reads"] == (
        "taipower_regional_supply_demand",
        "cwa_observation",
        "cwa_forecast_f_d0047_089",
        "cwa_forecast_f_d0047_091",
    )
    assert read_freeze_manifest(frozen).frozen_at > ended[0]


def test_a_database_of_another_schema_is_refused_before_importing_into_it(
    checkout: Path, stack: ImportingStack, sqlite_engine: Engine
) -> None:
    newest = MIGRATIONS[-1].id
    with sqlite_engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migration WHERE id = :id"), {"id": newest})

    with pytest.raises(FreezeSchemaError, match=newest):
        main([])

    assert stack.calls == []


def test_a_stack_that_does_not_import_freezes_without_importing(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def importing(*_: object, **__: object) -> None:
        raise AssertionError("imported although importing is not enabled")

    monkeypatch.setattr(freeze_module, "import_at_run_start", importing)

    assert main([]) == 0

    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {}
    assert capsys.readouterr().err == ""


def test_import_states_without_importing_enabled_warn_but_do_not_refuse_or_mark(
    checkout: Path, sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    """A linked worktree without the main checkout's settings looks like a stack without S3."""
    record_states(sqlite_engine, EVERY_STATE)

    assert main([]) == 0

    assert read_freeze_manifest(_frozen(checkout)).unverified_sources == {}
    [warning] = capsys.readouterr().err.splitlines()
    assert warning.startswith("WARNING: importing is not enabled here")
