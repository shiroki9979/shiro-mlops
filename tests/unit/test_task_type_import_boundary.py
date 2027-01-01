"""Package layers: contracts, task types, and the remaining ML-task flow (M13 A1).

Direct imports are scanned, because package initialisers still pull in Dagster at runtime
and a check on loaded modules would fail for reasons outside these packages. Feast is the
exception: nothing a task type, the API or a Dagster step imports may load it, so that one
is checked on the modules a fresh interpreter ends up with.

Named exceptions, and no others:
- the registry imports the three task-type modules;
- the input catalog imports the weather representative-point catalog (data layer).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.source_scan import (
    REPO_ROOT,
    SRC_DIR,
    direct_imports,
    forbidden_imports,
    package_of,
    scan_sources,
)

CONTRACTS_DIR = SRC_DIR / "shiro_mlops" / "contracts"
TASK_TYPES_DIR = SRC_DIR / "shiro_mlops" / "task_types"
PLATFORM = SRC_DIR / "shiro_mlops"
REGISTRY = "src/shiro_mlops/task_types/__init__.py"
INPUT_CATALOG = "src/shiro_mlops/contracts/input_catalog.py"
OUTPUT_CONTRACTS = SRC_DIR / "shiro_mlops" / "contracts" / "output_contracts.py"

FORBIDDEN_LAYER_PREFIXES = (
    "shiro_mlops.task_types",
    "shiro_mlops.tasks",
)
TASK_TYPE_ALLOWED_SHIRO = (
    "shiro_mlops.contracts",
    "shiro_mlops.task_types",
    "shiro_mlops.features.transformers",
    "shiro_mlops.models.evaluator",
    "shiro_mlops.core.constants",
    "shiro_mlops.core.datetime_utils",
)
DATA_LAYER_PREFIXES = (
    "shiro_mlops.data",
    "shiro_mlops.core.database",
    "sqlalchemy",
    "dagster",
    "feast",
)
SPECIFIC_TASK_TYPE_MODULES = (
    "shiro_mlops.task_types.recursive_regression",
    "shiro_mlops.task_types.direct_classification",
    "shiro_mlops.task_types.unsupervised_reconstruction",
)
OLD_IMPORT_PREFIXES = (
    "shiro_mlops.tasks.declaration",
    "shiro_mlops.tasks.input_catalog",
    "shiro_mlops.tasks.output_contracts",
    "shiro_mlops.tasks.types",
    "shiro_mlops.features.vocabulary",
)
OLD_MODULE_FILES = (
    "src/shiro_mlops/tasks/declaration.py",
    "src/shiro_mlops/tasks/input_catalog.py",
    "src/shiro_mlops/tasks/output_contracts.py",
    "src/shiro_mlops/tasks/types",
    "src/shiro_mlops/features/vocabulary.py",
)
CUTOVER_ROOTS = (
    REPO_ROOT / "src",
    REPO_ROOT / "tests",
    REPO_ROOT / "lab",
    REPO_ROOT / "scripts",
)


def _under(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)


def _disallowed_task_type_imports(source: str, package: str) -> list[str]:
    return [
        name
        for name in direct_imports(source, package)
        if (name == "shiro_mlops" or name.startswith("shiro_mlops."))
        and not _under(name, TASK_TYPE_ALLOWED_SHIRO)
    ]


def _package_for_scan(path: Path) -> str:
    try:
        return package_of(path)
    except ValueError:
        return ".".join(path.parent.relative_to(REPO_ROOT).parts)


def _old_imports(source: str, package: str) -> list[str]:
    return [name for name in direct_imports(source, package) if _under(name, OLD_IMPORT_PREFIXES)]


def test_contracts_never_import_task_types_or_tasks() -> None:
    offenders = scan_sources(
        CONTRACTS_DIR,
        lambda path, source: forbidden_imports(source, package_of(path), FORBIDDEN_LAYER_PREFIXES),
    )

    assert offenders == {}


def test_task_types_import_only_the_allowed_platform_modules() -> None:
    offenders = scan_sources(
        TASK_TYPES_DIR,
        lambda path, source: _disallowed_task_type_imports(source, package_of(path)),
    )

    assert offenders == {}


def test_task_types_never_import_data_layer_sqlalchemy_dagster_or_feast() -> None:
    offenders = scan_sources(
        TASK_TYPES_DIR,
        lambda path, source: forbidden_imports(source, package_of(path), DATA_LAYER_PREFIXES),
    )

    assert offenders == {}


def test_output_contracts_never_import_data_layer_sqlalchemy_dagster_or_feast() -> None:
    """Contracts score and judge models of every task type, so they share the boundary."""
    source = OUTPUT_CONTRACTS.read_text(encoding="utf-8")

    assert forbidden_imports(source, package_of(OUTPUT_CONTRACTS), DATA_LAYER_PREFIXES) == []


def test_only_the_input_catalog_imports_the_weather_representative_point_catalog() -> None:
    offenders = scan_sources(
        CONTRACTS_DIR,
        lambda path, source: forbidden_imports(source, package_of(path), ("shiro_mlops.data",)),
    )

    assert set(offenders) <= {INPUT_CATALOG}
    catalog_imports = offenders.get(INPUT_CATALOG, [])
    assert catalog_imports, "the named exception is unused; drop it from the test"
    assert all(_under(name, ("shiro_mlops.data.cwa_client",)) for name in catalog_imports)


def test_only_the_registry_imports_a_specific_task_type_module() -> None:
    offenders = scan_sources(
        PLATFORM,
        lambda path, source: forbidden_imports(
            source, package_of(path), SPECIFIC_TASK_TYPE_MODULES
        ),
    )

    assert set(offenders) == {REGISTRY}
    assert all(_under(name, SPECIFIC_TASK_TYPE_MODULES) for name in offenders[REGISTRY])


def test_moved_modules_leave_no_reexport_and_no_old_import_path() -> None:
    leftover_files = [path for path in OLD_MODULE_FILES if (REPO_ROOT / path).exists()]
    leftover_imports: dict[str, list[str]] = {}
    for root in CUTOVER_ROOTS:
        leftover_imports.update(
            scan_sources(root, lambda path, source: _old_imports(source, _package_for_scan(path)))
        )

    assert leftover_files == []
    assert leftover_imports == {}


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
        "from ..data import repository",
        "from ..core import database",
        "def train():\n    import dagster\n",
        "from shiro_mlops.tasks.runner import TaskRuntime",
        "from shiro_mlops.features.vocabulary import CALENDAR",
        "from shiro_mlops.core.config import settings",
    ],
)
def test_scan_rejects_imports_outside_the_task_type_allowlist(source: str) -> None:
    package = "shiro_mlops.task_types"
    data_hits = forbidden_imports(source, package, DATA_LAYER_PREFIXES)
    allowlist_hits = _disallowed_task_type_imports(source, package)

    assert data_hits or allowlist_hits


@pytest.mark.parametrize(
    "source",
    [
        "import pandas as pd",
        "from shiro_mlops.core.constants import DATETIME_COL",
        "from shiro_mlops.core.datetime_utils import standardize_taiwan_datetime",
        "from shiro_mlops.features.transformers import create_calendar_features",
        "from shiro_mlops.models.evaluator import evaluate_forecast",
        "from shiro_mlops.contracts.task_type import TaskType",
        "from shiro_mlops.contracts.vocabulary import CALENDAR",
        "from shiro_mlops.task_types.lightgbm_common import MODEL_FILE",
        "from . import lightgbm_common",
        "import dagster_like_but_not_dagster",
        "x = 'import dagster'",
    ],
)
def test_scan_allows_task_type_imports_inside_the_allowlist(source: str) -> None:
    package = "shiro_mlops.task_types"

    assert forbidden_imports(source, package, DATA_LAYER_PREFIXES) == []
    assert _disallowed_task_type_imports(source, package) == []


@pytest.mark.parametrize(
    "source",
    [
        "from shiro_mlops.task_types import get_task_type",
        "from shiro_mlops.tasks.runner import TaskRuntime",
        "import shiro_mlops.task_types.recursive_regression",
    ],
)
def test_scan_rejects_contracts_importing_task_types_or_tasks(source: str) -> None:
    assert forbidden_imports(source, "shiro_mlops.contracts", FORBIDDEN_LAYER_PREFIXES) != []


@pytest.mark.parametrize(
    "module",
    [
        "shiro_mlops.features",
        "shiro_mlops.task_types",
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


@pytest.mark.parametrize(
    "module",
    [
        "shiro_mlops.contracts.declaration",
        "shiro_mlops.contracts.input_catalog",
        "shiro_mlops.contracts.output_contracts",
        "shiro_mlops.contracts.task_type",
        "shiro_mlops.contracts.vocabulary",
    ],
)
def test_importing_a_contract_does_not_load_task_types(module: str) -> None:
    probe = (
        f"import sys, {module}; "
        "loaded = [name for name in sys.modules if name == 'shiro_mlops.task_types' "
        "or name.startswith('shiro_mlops.task_types.')]; "
        "sys.exit(bool(loaded))"
    )

    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stderr
