"""The suite runs on the default settings, whatever the developer's ``.env`` or shell sets."""

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

from shiro_mlops.core.config import Settings, settings
from tests.settings_isolation import UNREACHABLE_PORT

REPO_ROOT = Path(__file__).resolve().parents[2]
PATCHED_FOR_EVERY_TEST = {"ENVIRONMENT", "MLFLOW_TRACKING_URI"}
DATABASE_PORT = "TIMESCALE_PORT"


def test_tests_see_the_default_settings() -> None:
    defaults = Settings.model_construct().model_dump(exclude=PATCHED_FOR_EVERY_TEST)
    shared = settings.model_dump(exclude=PATCHED_FOR_EVERY_TEST)

    assert shared | {DATABASE_PORT: defaults[DATABASE_PORT]} == defaults
    assert Settings().model_dump(exclude=PATCHED_FOR_EVERY_TEST) == defaults


def test_the_shared_settings_never_name_the_hosts_database() -> None:
    """On the production host, the default address is the production database (#653)."""
    assert settings.TIMESCALE_PORT == UNREACHABLE_PORT
    assert make_url(settings.timescale_uri).port != Settings().TIMESCALE_PORT


def test_a_callers_settings_do_not_reach_the_tests(tmp_path: Path) -> None:
    """A run started beside a ``.env``, with settings in its environment, passes the check above."""
    (tmp_path / ".env").write_text("TIMESCALE_HOST=host-from-dotenv\n", encoding="utf-8")
    (tmp_path / "tasks").symlink_to(REPO_ROOT / "tasks")
    overridden = os.environ | {
        "HOURLY_LOAD_MIN_SAMPLES": "1",
        "cwa_location_allowlist": '{"Taipei": {"station_id": "C0A980", "geocode": "63000030"}}',
    }

    result = subprocess.run(
        [
            sys.executable,
            *("-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist"),
            *("-c", str(REPO_ROOT / "pyproject.toml"), "--rootdir", str(REPO_ROOT)),
            f"{Path(__file__).resolve()}::{test_tests_see_the_default_settings.__name__}",
        ],
        cwd=tmp_path,
        env=overridden,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
