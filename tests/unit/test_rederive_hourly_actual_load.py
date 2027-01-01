"""One-off re-derivation of hourly actual load from stored regional snapshots (ADR-0008 Notes)."""

from datetime import datetime, timedelta

import pandas as pd
import pytest
from rederive_hourly_actual_load import main
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.storage_time import from_storage_time
from shiro_mlops.data.hourly_actual_load import HourWindow
from shiro_mlops.data.hourly_actual_load_store import HourlyActualLoadStore
from shiro_mlops.data.taipower_regional_supply_demand import (
    TaipowerRegionalSupplyDemandSnapshot,
)
from tests.helpers import (
    FIXTURE_WRITTEN_AT,
    create_legacy_load_table,
    forget_schema_migrations,
    insert_legacy_load_row,
    insert_other_source_load_row,
    store_regional_snapshots,
    stored_load_known_at,
)

REGION_LOADS_WAN_KW = {"北部": 1000.0, "中部": 800.0, "南部": 1100.0, "東部": 100.0}
NATIONWIDE_MW = 30000.0  # 3000 萬瓩
DERIVED_SOURCE = "regional_snapshot_sum"

HOUR_A = datetime(2026, 9, 6, 18)
HOUR_B = datetime(2026, 9, 6, 19)
WINDOW = HourWindow(start=datetime(2026, 9, 6), end=datetime(2026, 9, 7))
WINDOW_ARGS = ["--start", "2026-09-06T00:00:00", "--end", "2026-09-07T00:00:00"]


@pytest.fixture
def store(sqlite_engine: Engine) -> HourlyActualLoadStore:
    return HourlyActualLoadStore(sqlite_engine)


def test_rederive_writes_supported_hours_and_keeps_a_derived_hour_unchanged(
    store: HourlyActualLoadStore, sqlite_engine: Engine
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A, HOUR_B])
    _write_hour(store, HOUR_B, 31234.0)

    written = store.rederive(WINDOW, min_samples=4)

    assert written["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert written["load_mw"].tolist() == [pytest.approx(NATIONWIDE_MW)]
    assert _stored_rows(sqlite_engine) == {
        HOUR_A: (pytest.approx(NATIONWIDE_MW), DERIVED_SOURCE),
        HOUR_B: (31234.0, DERIVED_SOURCE),
    }


def test_a_rederived_hour_is_known_from_its_samples_not_from_the_rederivation(
    store: HourlyActualLoadStore, sqlite_engine: Engine
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A])
    _store_snapshots(sqlite_engine, [HOUR_B], known_at=datetime(2026, 9, 6, 21, 13))

    store.rederive(WINDOW, min_samples=4)

    assert stored_load_known_at(sqlite_engine) == {
        HOUR_A: datetime(2026, 9, 6, 19),
        HOUR_B: datetime(2026, 9, 6, 21, 13),
    }


def test_rederive_leaves_a_legacy_hour_legacy(legacy_upgraded_engine: Engine) -> None:
    store = HourlyActualLoadStore(legacy_upgraded_engine)
    _store_snapshots(legacy_upgraded_engine, [HOUR_A])
    insert_legacy_load_row(legacy_upgraded_engine, HOUR_A, 26500.0)

    written = store.rederive(WINDOW, min_samples=4)

    assert written.empty
    assert _stored_rows(legacy_upgraded_engine)[HOUR_A] == (26500.0, None)


def test_rederive_does_not_derive_the_hour_starting_at_the_window_end(
    store: HourlyActualLoadStore, sqlite_engine: Engine
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A, HOUR_B])

    written = store.rederive(HourWindow(start=WINDOW.start, end=HOUR_B), min_samples=4)

    assert written["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert set(_stored_rows(sqlite_engine)) == {HOUR_A}


def test_dry_run_writes_nothing_and_lists_the_hours_a_run_then_writes(
    store: HourlyActualLoadStore, sqlite_engine: Engine
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A, HOUR_B])
    _write_hour(store, HOUR_B, 31234.0)

    planned = store.rederive(WINDOW, min_samples=4, dry_run=True)
    stored_after_dry_run = _stored_rows(sqlite_engine)
    written = store.rederive(WINDOW, min_samples=4)

    assert planned["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert stored_after_dry_run == {HOUR_B: (31234.0, DERIVED_SOURCE)}
    pd.testing.assert_frame_equal(written, planned)


def test_rederive_does_not_overwrite_a_row_written_after_it_found_the_free_hours(
    store: HourlyActualLoadStore, sqlite_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A, HOUR_B])
    find_occupied_hours = store._occupied_hours

    def schedule_writes_right_after_the_check(window: HourWindow) -> list[datetime]:
        occupied = find_occupied_hours(window)
        _write_hour(store, HOUR_B, 31234.0)
        return occupied

    monkeypatch.setattr(store, "_occupied_hours", schedule_writes_right_after_the_check)

    written = store.rederive(WINDOW, min_samples=4)

    assert written["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert _stored_rows(sqlite_engine) == {
        HOUR_A: (pytest.approx(NATIONWIDE_MW), DERIVED_SOURCE),
        HOUR_B: (31234.0, DERIVED_SOURCE),
    }


HOUR_C = datetime(2026, 9, 6, 20)
HOUR_D = datetime(2026, 9, 6, 21)


@pytest.fixture
def history(legacy_upgraded_engine: Engine) -> Engine:
    """Stored rows of every kind in ``WINDOW``, on snapshots that support A, C, D and 22:00.

    A is a derived hour with a stale value and knowledge time; B is derived but has too few
    samples; C is a legacy row, D another source's; nothing holds 22:00. The derived hour
    23:00 has no snapshot at all.
    """
    store = HourlyActualLoadStore(legacy_upgraded_engine)
    _store_snapshots(legacy_upgraded_engine, [HOUR_A], known_at=datetime(2026, 9, 6, 19, 25))
    _store_snapshots(legacy_upgraded_engine, [HOUR_C, HOUR_D, datetime(2026, 9, 6, 22)])
    store_regional_snapshots(
        legacy_upgraded_engine, _snapshots_for_hour(HOUR_B)[: 3 * 4], known_at=HOUR_B
    )
    for hour in (HOUR_A, HOUR_B, datetime(2026, 9, 6, 23)):
        _write_hour(store, hour, 31234.0)
    insert_legacy_load_row(legacy_upgraded_engine, HOUR_C, 26500.0)
    insert_other_source_load_row(legacy_upgraded_engine, HOUR_D, 27500.0)
    return legacy_upgraded_engine


def test_recomputing_stored_hours_rewrites_only_the_derived_hours_snapshots_support(
    history: Engine,
) -> None:
    rows_before, known_before = _stored_rows(history), stored_load_known_at(history)

    recomputation = HourlyActualLoadStore(history).recompute_stored(WINDOW, min_samples=4)

    assert recomputation.recomputed["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert recomputation.kept_hours == [HOUR_B, datetime(2026, 9, 6, 23)]
    assert _stored_rows(history) == rows_before | {
        HOUR_A: (pytest.approx(NATIONWIDE_MW), DERIVED_SOURCE)
    }
    assert stored_load_known_at(history) == known_before | {HOUR_A: datetime(2026, 9, 6, 19, 25)}


def test_recomputing_stored_hours_again_changes_no_row(history: Engine) -> None:
    store = HourlyActualLoadStore(history)
    first = store.recompute_stored(WINDOW, min_samples=4)
    rows, known_at = _stored_rows(history), stored_load_known_at(history)

    second = store.recompute_stored(WINDOW, min_samples=4)

    assert (_stored_rows(history), stored_load_known_at(history)) == (rows, known_at)
    pd.testing.assert_frame_equal(second.recomputed, first.recomputed)
    assert second.kept_hours == first.kept_hours


def test_recomputing_leaves_derived_hours_outside_the_window(
    store: HourlyActualLoadStore, sqlite_engine: Engine
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A, HOUR_B])
    _write_hour(store, HOUR_A, 31234.0)
    _write_hour(store, HOUR_B, 31234.0)

    recomputation = store.recompute_stored(HourWindow(WINDOW.start, HOUR_B), min_samples=4)

    assert recomputation.recomputed["datetime"].tolist() == [pd.Timestamp(HOUR_A)]
    assert _stored_rows(sqlite_engine)[HOUR_B] == (31234.0, DERIVED_SOURCE)


def test_cli_recomputes_stored_hours_and_counts_those_it_kept(
    history: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main([*WINDOW_ARGS, "--recompute-existing"], engine=history)

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines() == [
        "           datetime  load_mw  sample_count            known_at",
        "2026-09-06 18:00:00  30000.0             6 2026-09-06 19:25:00",
        "Cannot be derived, kept as stored: 2026-09-06T19:00:00",
        "Cannot be derived, kept as stored: 2026-09-06T23:00:00",
        "Recomputed 1 hours and kept 2 hours in [2026-09-06T00:00:00, 2026-09-07T00:00:00).",
    ]
    assert _stored_rows(history)[HOUR_A] == (NATIONWIDE_MW, DERIVED_SOURCE)


def test_cli_dry_run_of_a_recomputation_reports_the_same_hours_and_writes_none(
    history: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    before = (_stored_rows(history), stored_load_known_at(history))

    main([*WINDOW_ARGS, "--recompute-existing", "--dry-run"], engine=history)
    planned = capsys.readouterr().out.splitlines()
    after_dry_run = (_stored_rows(history), stored_load_known_at(history))
    main([*WINDOW_ARGS, "--recompute-existing"], engine=history)
    done = capsys.readouterr().out.splitlines()

    assert after_dry_run == before
    assert planned[:-1] == done[:-1]
    assert planned[-1] == (
        "Would recompute 1 hours and keep 2 hours in [2026-09-06T00:00:00, 2026-09-07T00:00:00)."
    )


def test_cli_dry_run_prints_the_hours_it_would_write_and_writes_none(
    sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A])

    exit_code = main([*WINDOW_ARGS, "--dry-run"], engine=sqlite_engine)

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines() == [
        "           datetime  load_mw  sample_count            known_at",
        "2026-09-06 18:00:00  30000.0             6 2026-09-06 19:00:00",
        "Would write 1 hours in [2026-09-06T00:00:00, 2026-09-07T00:00:00).",
    ]
    assert _stored_rows(sqlite_engine) == {}


def test_cli_prints_the_hours_it_wrote(
    sqlite_engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    _store_snapshots(sqlite_engine, [HOUR_A])

    exit_code = main([*WINDOW_ARGS, "--min-samples", "6"], engine=sqlite_engine)

    assert exit_code == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "Wrote 1 hours in [2026-09-06T00:00:00, 2026-09-07T00:00:00)."
    )
    assert _stored_rows(sqlite_engine) == {HOUR_A: (NATIONWIDE_MW, DERIVED_SOURCE)}


def test_cli_migrates_a_load_table_that_predates_the_source_and_subject_columns(
    sqlite_engine: Engine,
) -> None:
    with sqlite_engine.begin() as connection:
        connection.execute(text("DROP TABLE raw_taipower_load"))
    create_legacy_load_table(sqlite_engine)
    forget_schema_migrations(sqlite_engine)
    _store_snapshots(sqlite_engine, [HOUR_A])

    exit_code = main(WINDOW_ARGS, engine=sqlite_engine)

    assert exit_code == 0
    assert _stored_rows(sqlite_engine) == {
        datetime(2026, 8, 20, 8): (26500.0, None),
        HOUR_A: (NATIONWIDE_MW, DERIVED_SOURCE),
    }


def test_cli_rejects_a_window_ending_after_the_latest_completed_hour() -> None:
    with pytest.raises(SystemExit, match="unfinished hours must not be derived"):
        main(["--start", "2026-09-06T00:00:00", "--end", "2999-01-01T00:00:00"])


def test_cli_rejects_a_window_that_does_not_start_before_its_end() -> None:
    with pytest.raises(SystemExit, match="must be earlier than --end"):
        main(["--start", "2026-09-07T00:00:00", "--end", "2026-09-06T00:00:00"])


def _store_snapshots(
    engine: Engine, hours: list[datetime], *, known_at: datetime | None = None
) -> None:
    """Store six four-region samples per hour, ten minutes apart, known before the hour ends."""
    for hour in hours:
        store_regional_snapshots(
            engine, _snapshots_for_hour(hour), known_at=known_at or hour + timedelta(minutes=51)
        )


def _write_hour(store: HourlyActualLoadStore, hour: datetime, load_mw: float) -> None:
    """A derived hour whose stored value and knowledge time no snapshot supports."""
    store.write(
        pd.DataFrame({"datetime": [hour], "load_mw": [load_mw], "known_at": FIXTURE_WRITTEN_AT})
    )


def _snapshots_for_hour(hour: datetime) -> list[TaipowerRegionalSupplyDemandSnapshot]:
    return [
        TaipowerRegionalSupplyDemandSnapshot(
            observed_at=hour + timedelta(minutes=minute),
            region=region,
            source_time=hour + timedelta(minutes=minute),
            generation_wan_kw=None,
            load_wan_kw=load,
            raw_payload={},
        )
        for minute in range(0, 60, 10)
        for region, load in REGION_LOADS_WAN_KW.items()
    ]


def _stored_rows(engine: Engine) -> dict[datetime, tuple[float, str | None]]:
    """Every stored nationwide row with its source, legacy rows included."""
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT time, load_mw, source FROM raw_taipower_load WHERE subject = 'nationwide'")
        ).all()
    return {from_storage_time(row.time, column="time"): (row.load_mw, row.source) for row in rows}


@pytest.mark.parametrize(
    ("start", "end", "named"),
    [
        ("2026-09-06T18:30:00", "2026-09-06T19:00:00", "--start"),
        ("2026-09-06T18:00:01", "2026-09-06T19:00:00", "--start"),
        ("2026-09-06T18:00:00.000001", "2026-09-06T19:00:00", "--start"),
        ("2026-09-06T18:00:00", "2026-09-06T19:10:00", "--end"),
    ],
)
def test_cli_rejects_a_window_edge_inside_an_hour(start: str, end: str, named: str) -> None:
    """Half an hour's samples would be stored as that hour's mean and never overwritten."""
    with pytest.raises(SystemExit, match=f"{named} .* whole hour"):
        main(["--start", start, "--end", end])


@pytest.mark.parametrize(
    ("start", "end", "named"),
    [
        ("2026-09-06T18:00:00+08:00", "2026-09-06T19:00:00", "--start"),
        ("2026-09-06T18:00:00", "2026-09-06T19:00:00Z", "--end"),
    ],
)
def test_cli_rejects_a_time_with_a_utc_offset_instead_of_crashing(
    start: str, end: str, named: str
) -> None:
    with pytest.raises(SystemExit, match=f"{named} .* without a UTC offset"):
        main(["--start", start, "--end", end])


def test_cli_rejects_a_window_edge_inside_an_hour_before_touching_the_database(
    legacy_upgraded_engine: Engine,
) -> None:
    _store_snapshots(legacy_upgraded_engine, [HOUR_A])
    inside_the_hour = (HOUR_A + timedelta(minutes=30)).isoformat()
    stored_before = _stored_rows(legacy_upgraded_engine)

    with pytest.raises(SystemExit):
        main(
            ["--start", inside_the_hour, "--end", (HOUR_A + timedelta(hours=1)).isoformat()],
            engine=legacy_upgraded_engine,
        )

    assert _stored_rows(legacy_upgraded_engine) == stored_before
