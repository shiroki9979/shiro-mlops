"""CLIs must print ``--help`` when docstrings are stripped (``python -OO``) or deleted."""

import subprocess
import sys
from pathlib import Path

import pytest
from rederive_hourly_actual_load import CLI_DESCRIPTION as REDERIVE_DESCRIPTION

from shiro_mlops.deployment.host_check import CLI_DESCRIPTION as HOST_CHECK_DESCRIPTION
from shiro_mlops.deployment.host_update import CLI_DESCRIPTION as HOST_UPDATE_DESCRIPTION
from shiro_mlops.freeze import CLI_DESCRIPTION as FREEZE_DESCRIPTION
from shiro_mlops.handoff import CLI_DESCRIPTION as HANDOFF_DESCRIPTION
from shiro_mlops.ingestion_comparison.cli import CLI_DESCRIPTION as INGESTION_COMPARISON_DESCRIPTION
from shiro_mlops.pipelines import smoke_check
from shiro_mlops.pipelines.smoke_check import CLI_DESCRIPTION as SMOKE_CHECK_DESCRIPTION
from shiro_mlops.raw_backfill.cli import CLI_DESCRIPTION as RAW_BACKFILL_DESCRIPTION
from shiro_mlops.raw_import.cli import CLI_DESCRIPTION as RAW_IMPORT_DESCRIPTION

REPO_ROOT = Path(__file__).resolve().parents[2]


def _unwrapped(help_text: str) -> str:
    return " ".join(help_text.split())


@pytest.mark.parametrize(
    ("command", "description"),
    [
        pytest.param(
            ["scripts/rederive_hourly_actual_load.py"],
            REDERIVE_DESCRIPTION,
            id="rederive_hourly_actual_load",
        ),
        pytest.param(
            ["-m", "shiro_mlops.pipelines.smoke_check"],
            SMOKE_CHECK_DESCRIPTION,
            id="smoke_check",
        ),
        pytest.param(
            ["-m", "shiro_mlops.deployment.host_update"],
            HOST_UPDATE_DESCRIPTION,
            id="host_update",
        ),
        pytest.param(
            ["-m", "shiro_mlops.deployment.host_check"],
            HOST_CHECK_DESCRIPTION,
            id="host_check",
        ),
        pytest.param(
            ["-m", "shiro_mlops.freeze"],
            FREEZE_DESCRIPTION,
            id="freeze",
        ),
        pytest.param(
            ["-m", "shiro_mlops.handoff"],
            HANDOFF_DESCRIPTION,
            id="handoff",
        ),
        pytest.param(
            ["-m", "shiro_mlops.raw_import"],
            RAW_IMPORT_DESCRIPTION,
            id="raw_import",
        ),
        pytest.param(
            ["-m", "shiro_mlops.raw_backfill"],
            RAW_BACKFILL_DESCRIPTION,
            id="raw_backfill",
        ),
        pytest.param(
            ["-m", "shiro_mlops.ingestion_comparison"],
            INGESTION_COMPARISON_DESCRIPTION,
            id="ingestion_comparison",
        ),
    ],
)
def test_help_starts_without_docstrings(command: list[str], description: str) -> None:
    result = subprocess.run(
        [sys.executable, "-OO", *command, "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert description in _unwrapped(result.stdout)


def test_smoke_check_help_starts_without_module_docstring(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(smoke_check, "__doc__", None)

    with pytest.raises(SystemExit) as exit_info:
        smoke_check.main(["--help"])

    assert exit_info.value.code == 0
    assert SMOKE_CHECK_DESCRIPTION in _unwrapped(capsys.readouterr().out)
