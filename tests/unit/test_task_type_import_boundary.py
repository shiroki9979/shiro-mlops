"""ADR-0009: task types never touch the data layer and never see Dagster.

Direct imports are scanned, because package initialisers still pull in Dagster at runtime
and a check on loaded modules would fail for reasons outside task types.
"""

import pytest

from tests.source_scan import SRC_DIR, forbidden_imports, package_of, scan_sources

TASK_TYPES_DIR = SRC_DIR / "shiro_mlops" / "tasks" / "types"
FORBIDDEN_PREFIXES = (
    "shiro_mlops.data",
    "shiro_mlops.core.database",
    "sqlalchemy",
    "dagster",
)


def test_task_types_never_import_data_layer_sqlalchemy_or_dagster() -> None:
    offenders = scan_sources(
        TASK_TYPES_DIR,
        lambda path, source: forbidden_imports(source, package_of(path), FORBIDDEN_PREFIXES),
    )

    assert offenders == {}


def test_output_contracts_never_import_data_layer_sqlalchemy_or_dagster() -> None:
    """Contracts score and judge models of every task type, so they share the boundary."""
    path = SRC_DIR / "shiro_mlops" / "tasks" / "output_contracts.py"
    source = path.read_text(encoding="utf-8")

    assert forbidden_imports(source, package_of(path), FORBIDDEN_PREFIXES) == []


@pytest.mark.parametrize(
    "source",
    [
        "import dagster",
        "from dagster import asset",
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
