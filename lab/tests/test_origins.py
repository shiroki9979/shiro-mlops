"""Offline unit tests for lab.origins (public seam: main CLI over a data freeze)."""

from datetime import datetime
from pathlib import Path

import pytest
from lab.origins import main as origins_main
from lab.tests.sources import build_source, fast_backtest_task
from shiro_mlops.freeze import freeze_data
from shiro_mlops.ml_tasks.definition import TaskDefinition
from sqlalchemy import create_engine


@pytest.fixture(scope="module")
def task() -> TaskDefinition:
    return fast_backtest_task()


@pytest.fixture(scope="module")
def freeze(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("origins")
    build_source(directory / "source.db")
    return freeze_data(
        create_engine(f"sqlite:///{directory / 'source.db'}"),
        directory / "freezes",
        git_revision="0" * 40,
        clock=lambda: datetime(2026, 9, 21, 1, 0),
    )


def _run(
    task: TaskDefinition,
    freeze: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
) -> str:
    monkeypatch.setattr("lab.origins.deployed_task", lambda task_id: task)
    exit_code = origins_main(
        [task.task_id, "--freeze", str(freeze), "--horizon-hours", "6", *extra]
    )
    assert exit_code == 0
    return capsys.readouterr().out


def test_cli_lists_standard_origins_and_a_sufficient_split(
    task: TaskDefinition,
    freeze: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _run(task, freeze, monkeypatch, capsys, "--eval-days", "1")

    assert f"freeze: {freeze}" in output
    assert "training cutoff: 2026-09-21T01:00:00" in output
    assert "mode: standard" in output
    # 第一版預報 09-18 00:30 入庫；最後一個起點須留 6 小時有負載的目標時段。
    assert "run: 2026-09-18T01:15:00 .. 2026-09-20T17:15:00 (65 h)" in output
    assert "eval origins: 3 (2026-09-20T00:15:00 .. 2026-09-20T12:15:00)" in output
    assert "search origins: 7 (2026-09-18T06:15:00 .. 2026-09-19T18:15:00)" in output
    assert "sufficient: yes" in output


def test_cli_explain_groups_rejected_origins_by_the_failed_check(
    task: TaskDefinition,
    freeze: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _run(task, freeze, monkeypatch, capsys, "--explain")

    assert (
        "rejected: 2026-09-09T00:15:00 .. 2026-09-18T00:15:00 (217 h): forecast storage" in output
    )
    assert "sufficient: no" in output


def test_cli_screens_the_weather_known_mode_without_forecasts(
    task: TaskDefinition,
    freeze: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = _run(task, freeze, monkeypatch, capsys, "--mode", "weather_known", "--explain")

    assert "mode: weather_known" in output
    # 錨點 09-17 23:00 是第 216 個負載小時，於 09-18 00:15 已知。
    assert "run: 2026-09-18T00:15:00 .. 2026-09-20T17:15:00 (66 h)" in output
    assert "minimum history" in output
    assert "forecast storage" not in output
