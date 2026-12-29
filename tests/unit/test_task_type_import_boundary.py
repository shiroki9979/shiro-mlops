"""ADR-0009: task types never touch the data layer and never see Dagster or Feast.

Direct imports are scanned, because package initialisers still pull in Dagster at runtime
and a check on loaded modules would fail for reasons outside task types. Feast is the
exception: nothing a task type, the API or a Dagster step imports may load it, so that one
is checked on the modules a fresh interpreter ends up with.
"""

import subprocess
import sys

import pytest

from tests.source_scan import SRC_DIR, forbidden_imports, package_of, scan_sources

TASK_TYPES_DIR = SRC_DIR / "shiro_mlops" / "tasks" / "types"
FORBIDDEN_PREFIXES = (
    "shiro_mlops.data",
    "shiro_mlops.core.database",
    "sqlalchemy",
    "dagster",
    "feast",
)


def test_task_types_never_import_data_layer_sqlalchemy_dagster_or_feast() -> None:
    offenders = scan_sources(
        TASK_TYPES_DIR,
        lambda path, source: forbidden_imports(source, package_of(path), FORBIDDEN_PREFIXES),
    )

    assert offenders == {}


def test_output_contracts_never_import_data_layer_sqlalchemy_dagster_or_feast() -> None:
    """Contracts score and judge models of every task type, so they share the boundary."""
    path = SRC_DIR / "shiro_mlops" / "tasks" / "output_contracts.py"
    source = path.read_text(encoding="utf-8")

    assert forbidden_imports(source, package_of(path), FORBIDDEN_PREFIXES) == []


@pytest.mark.parametrize(
    "source",
    [
        "import dagster",
        "from dagster import asset",
        "import feast.types",
        "from feast import FeatureStore",
        "from sqlalchemy.engine import Engine",
        "import shiro_mlops.data.repository",
        "from shiro_mlops.data.repository import TimescaleRepository",
        "from shiro_mlops import data",
        "from shiro_mlops.core import database",
        "from shiro_mlops.core.database import get_engine",
        "from ...data import repository",
        "from ...core import database",
        "def train():\n    import dagster\n",
    ],
)
def test_scan_rejects_forbidden_direct_import(source: str) -> None:
    assert forbidden_imports(source, "shiro_mlops.tasks.types", FORBIDDEN_PREFIXES) != []


@pytest.mark.parametrize(
    "source",
    [
        "import pandas as pd",
        "from shiro_mlops.core.constants import DATETIME_COL",
        "from shiro_mlops.core import constants",
        "from shiro_mlops.features.transformers import create_calendar_features",
        "from shiro_mlops.tasks.types.base import TaskType",
        "from . import base",
        "from .metadata import ModelFormat",
        "import dagster_like_but_not_dagster",
        "x = 'import dagster'",
    ],
)
def test_scan_allows_imports_outside_the_boundary(source: str) -> None:
    assert forbidden_imports(source, "shiro_mlops.tasks.types", FORBIDDEN_PREFIXES) == []


@pytest.mark.parametrize(
    "module",
    [
        "shiro_mlops.features",
        "shiro_mlops.tasks.types",
        "shiro_mlops.service.api",
        "shiro_mlops.pipelines.definitions",
    ],
)
def test_importing_the_runtime_entry_points_does_not_load_feast(module: str) -> None:
    """Feast costs over a second to import and every Dagster step process would pay it."""
    probe = f"import sys, {module}; sys.exit('feast' in sys.modules)"

    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stderr
