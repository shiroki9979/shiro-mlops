"""The comparison commands, run against two SQLite databases."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.ingestion_comparison import cli
from shiro_mlops.raw_import.importer import import_raw_responses
from shiro_mlops.raw_responses.objects import RawResponseObject
from tests.raw_import_objects import (
    LOCATIONS,
    T0,
    objects_holding,
    one_object_of_every_source,
    supply_demand,
)

PERIOD = ["--start", "2026-12-20T09:00", "--end", "2026-12-20T09:10"]


@pytest.fixture
def baseline(tmp_path: Path) -> Iterator[Engine]:
    yield from _imported(tmp_path / "baseline.db", one_object_of_every_source())


@pytest.fixture
def candidate(tmp_path: Path) -> Iterator[Engine]:
    yield from _imported(tmp_path / "candidate.db", one_object_of_every_source())


def _imported(path: Path, objects: list[RawResponseObject]) -> Iterator[Engine]:
    engine = get_timescale_engine(f"sqlite:///{path}")
    ensure_timescale_hypertables(engine)
    _import(engine, objects)
    yield engine
    engine.dispose()


def _import(engine: Engine, objects: list[RawResponseObject]) -> None:
    import_raw_responses(engine, objects_holding(objects), locations=LOCATIONS)


@pytest.fixture
def sides(baseline: Engine, candidate: Engine) -> list[str]:
    return ["--baseline", str(baseline.url), "--candidate", str(candidate.url)]


def _change(engine: Engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def test_equal_databases_exit_zero_with_rows_and_hashes_of_every_table(
    sides: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["tables", *sides]) == 0

    printed = capsys.readouterr().out
    assert "Mode: strict" in printed
    assert "raw_cwa_township_forecast: same" in printed
    assert "baseline 4 rows, sha256 " in printed
    assert "raw_import_object: same" in printed
    assert printed.endswith("PASSED\n")


def test_a_difference_exits_non_zero_with_its_table_count_and_first_keys(
    sides: list[str], candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _change(candidate, "DELETE FROM raw_taipower_regional_supply_demand_snapshot")

    assert cli.main(["tables", *sides, "--keys-shown", "1"]) == 1

    printed = capsys.readouterr().out
    assert "raw_taipower_regional_supply_demand_snapshot: DIFFERENT" in printed
    assert "  only in the baseline: 2, the first 1:\n    observed_at=2026-12-20" in printed
    assert printed.count("region=") == 1
    assert printed.endswith("FAILED\n")


def test_cutover_mode_prints_what_it_converted_and_passes(
    sides: list[str], baseline: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _change(baseline, "UPDATE raw_cwa_observation_batch SET raw_payload = '\"s3cr3t payload\"'")
    _change(baseline, "DELETE FROM raw_import_object")
    assert cli.main(["tables", *sides]) == 1
    assert "s3cr3t" not in capsys.readouterr().out

    assert cli.main(["tables", *sides, "--mode", "cutover"]) == 0

    printed = capsys.readouterr().out
    assert "Mode: cutover" in printed
    assert "  expected: raw_payload not compared: 1 rows" in printed
    assert "  expected: fetched_at taken from created_at: 0 rows" in printed
    assert "s3cr3t" not in printed


@pytest.mark.parametrize("before", ["2026-12-20T09:10", "2026-12-20T01:10:00+00:00"])
def test_the_range_is_taiwan_time_unless_it_states_an_offset(
    before: str, sides: list[str], candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _import(candidate, [supply_demand(T0 + timedelta(minutes=10))])
    assert cli.main(["tables", *sides]) == 1

    assert cli.main(["tables", *sides, "--before", before]) == 0

    assert "Range: before 2026-12-20 09:10:00+08:00" in capsys.readouterr().out


def test_the_parallel_check_exits_zero_when_the_cloud_has_everything(
    sides: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["parallel", *sides, *PERIOD]) == 0

    printed = capsys.readouterr().out
    assert "Period: 2026-12-20 09:00:00+08:00 until 2026-12-20 09:10:00+08:00" in printed
    assert "cwa_observation: 2 checked, 0 missing, 0 only in the candidate" in printed
    assert "raw_cwa_township_forecast: 4 compared, 0 different" in printed
    assert printed.endswith("PASSED\n")


def test_the_parallel_check_exits_non_zero_listing_what_the_cloud_lacks(
    sides: list[str], candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _change(candidate, "DELETE FROM raw_taipower_supply_demand_snapshot")
    _change(candidate, "UPDATE raw_cwa_station_observation SET temperature_c = 1")

    assert cli.main(["parallel", *sides, *PERIOD]) == 1

    printed = capsys.readouterr().out
    assert (
        "taipower_supply_demand: 1 checked, 1 missing, 0 only in the candidate\n"
        "  observed_at=2026-12-20 09:00:00+08:00\n" in printed
    )
    assert "raw_cwa_station_observation: 2 compared, 2 different\n  observed_at=" in printed
    assert printed.endswith("FAILED\n")


def test_comparing_nothing_exits_non_zero_and_says_so(
    sides: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["tables", *sides, "--before", "2026-12-01"]) == 1

    printed = capsys.readouterr()
    assert "raw_cwa_township_forecast: NO ROWS COMPARED\n" in printed.out
    assert printed.out.endswith("FAILED\n")
    assert "no data row of either database is in the range" in printed.err

    assert cli.main(["parallel", *sides, "--start", "2026-12-01", "--end", "2026-12-02"]) == 1

    printed = capsys.readouterr()
    assert "cwa_observation: NOTHING CHECKED, 0 checked, 0 missing" in printed.out
    assert "raw_cwa_township_forecast: NOTHING COMPARED, 0 compared" in printed.out
    assert printed.out.endswith("FAILED\n")
    assert "the baseline first stored nothing in the period" in printed.err


def test_one_empty_table_or_source_is_marked_and_does_not_fail(
    sides: list[str], baseline: Engine, candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    for engine in (baseline, candidate):
        _change(engine, "DELETE FROM raw_taipower_regional_supply_demand_snapshot")

    assert cli.main(["tables", *sides]) == 0
    printed = capsys.readouterr().out
    assert "raw_taipower_regional_supply_demand_snapshot: NO ROWS COMPARED\n" in printed
    assert printed.count("NO ROWS COMPARED") == 1

    assert cli.main(["parallel", *sides, *PERIOD]) == 0
    printed = capsys.readouterr().out
    assert "taipower_regional_supply_demand: NOTHING CHECKED, 0 checked" in printed
    assert printed.count("NOTHING CHECKED") == 1


def test_databases_with_other_migrations_are_refused(
    sides: list[str], candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _change(candidate, "DELETE FROM schema_migration WHERE id LIKE '0015%'")

    for command in (["tables", *sides], ["parallel", *sides, *PERIOD]):
        assert cli.main(command) == 1
        assert "only the baseline: ['0015_" in capsys.readouterr().err


def test_an_unreachable_database_is_named_without_its_password(
    sides: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    unreachable = "postgresql+psycopg2://operator:s3cr3t@127.0.0.1:1/shiro"

    assert cli.main(["tables", *sides[:2], "--candidate", unreachable]) == 1

    captured = capsys.readouterr()
    assert "Cannot read the candidate: OperationalError" in captured.err
    assert "operator:***@127.0.0.1:1/shiro" in captured.out
    assert "s3cr3t" not in captured.out + captured.err


@pytest.mark.parametrize("check", [["tables"], ["parallel", *PERIOD]], ids=["tables", "parallel"])
def test_a_database_that_fails_midway_is_reported_by_its_kind_alone(
    check: list[str], sides: list[str], candidate: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _change(candidate, "DROP TABLE schema_migration")

    assert cli.main([*check, *sides]) == 1

    captured = capsys.readouterr()
    assert captured.err == "Cannot compare the databases: OperationalError\n"
    assert "PASSED" not in captured.out


@pytest.mark.parametrize(
    "arguments",
    [
        ["tables", "--baseline", "sqlite:///a.db"],
        ["tables", "--baseline", "nonsense", "--candidate", "sqlite:///a.db"],
        ["tables", "--baseline", "sqlite:///a.db", "--candidate", "sqlite:///a.db"],
        ["tables", "--baseline", "sqlite:///a.db", "--candidate", "sqlite:///b.db"],
    ],
    ids=["one database", "not a URI", "the same database", "no such file"],
)
def test_a_wrong_call_exits_two_and_creates_no_file(
    arguments: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exited:
        cli.main(arguments)

    assert exited.value.code == 2
    assert list(tmp_path.glob("*.db")) == []


@pytest.mark.parametrize(
    "period",
    [[], PERIOD[:2], ["--start", "2026-12-20T09:10", "--end", "2026-12-20T09:10"]],
    ids=["no period", "no end", "empty"],
)
def test_a_period_needs_a_start_and_a_later_end(period: list[str], sides: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main(["parallel", *sides, *period])

    assert exited.value.code == 2
