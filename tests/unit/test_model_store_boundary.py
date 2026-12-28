"""#536: the model store is internal to ``ModelVersions``; no other module in ``src`` reaches into it.

Outside ``src/shiro_mlops/tasks/model_versions.py`` nothing builds or names ``ModelStore``,
reads a store's roots or activations, or calls the functions that make up a stored model's
path or write and delete its directory. ``src/shiro_mlops/tasks/model_store.py`` is the
store itself. Its errors, result types and ``model_directory_sha256`` stay importable.
"""

import ast

import pytest

from tests.source_scan import SRC_DIR, scan_sources

STORE_MODULES = {
    "src/shiro_mlops/tasks/model_store.py",
    "src/shiro_mlops/tasks/model_versions.py",
}
STORE_MODULE = "shiro_mlops.tasks.model_store"
STORE_NAMES = frozenset(
    {
        "ModelStore",
        "model_directory",
        "task_directory",
        "root_for",
        "save_model",
        "store_directory",
        "delete_model",
    }
)
# LightGBM Booster 也有 save_model 方法；存放的 save_model 是函式，由 import 與 module 屬性兩條規則涵蓋。
STORE_ATTRIBUTES = (STORE_NAMES - {"save_model"}) | {"root", "handoffs_root", "activations"}


def _store_module_names(tree: ast.AST) -> set[str]:
    """The dotted names by which ``tree`` can refer to the store's module."""
    package, _, module = STORE_MODULE.rpartition(".")
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {
                alias.asname or alias.name for alias in node.names if alias.name == STORE_MODULE
            }
        elif isinstance(node, ast.ImportFrom) and (node.level or node.module == package):
            names |= {alias.asname or alias.name for alias in node.names if alias.name == module}
    return names


def _store_uses(source: str) -> list[str]:
    """Each use of the store's internals, as ``<line>: <name>``."""
    tree = ast.parse(source)
    module_names = _store_module_names(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found += [
                (node.lineno, alias.name) for alias in node.names if alias.name in STORE_NAMES
            ]
        elif isinstance(node, ast.Attribute):
            through_module = ast.unparse(node.value) in module_names and node.attr in STORE_NAMES
            if through_module or node.attr in STORE_ATTRIBUTES:
                found.append((node.lineno, node.attr))
    return [f"{line}: {name}" for line, name in sorted(found)]


def test_only_model_versions_reaches_into_the_model_store() -> None:
    users = scan_sources(SRC_DIR, lambda path, source: _store_uses(source))

    assert {path: uses for path, uses in users.items() if path not in STORE_MODULES} == {}


@pytest.mark.parametrize(
    "source",
    [
        "from shiro_mlops.tasks.model_store import ModelStore",
        "from shiro_mlops.tasks.model_versions import ModelStore",
        "from .model_store import model_directory as where",
        "if TYPE_CHECKING:\n    from shiro_mlops.tasks.model_store import ModelStore\n",
        "from shiro_mlops.tasks import model_store\nmodel_store.save_model(root, task_id, model)",
        "from . import model_store as files\nfiles.save_model(root, task_id, model)",
        "import shiro_mlops.tasks.model_store\nshiro_mlops.tasks.model_store.save_model(r, t, m)",
        "import shiro_mlops.tasks.model_store as files\nfiles.ModelStore(root)",
        "models.root_for(provenance)",
        "models.root / task_id",
        "self._models.store.handoffs_root",
        "models.activations.append(row)",
    ],
)
def test_the_scan_rejects_reaching_into_the_store(source: str) -> None:
    assert _store_uses(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "from shiro_mlops.tasks.model_store import ModelNotStoredError, model_directory_sha256",
        "from shiro_mlops.tasks import model_store\nmodel_store.model_directory_sha256(path)",
        "self.booster.save_model(str(directory / MODEL_FILE))",
        "open_model_versions(engine, models_root=a, handoffs_root=b, serving_dir=c)",
        "def replay(activations):\n    return activations.history(task_id)",
        "models.store_handoff(task_id, source)",
        "x = 'ModelStore'",
    ],
)
def test_the_scan_allows_the_entry_and_the_stores_results(source: str) -> None:
    assert _store_uses(source) == []
