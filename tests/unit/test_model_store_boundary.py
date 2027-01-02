"""#534, #535, #536: a task's model versions are read, loaded and written only through ``ModelVersions``.

Outside ``src/shiro_mlops/ml_tasks/model_versions.py`` nothing in ``src``:

- builds or names ``ModelStore``, reads a store's roots or activations, or uses the
  functions that make up a stored model's path, lock, verify, load, write or delete its
  directory. ``src/shiro_mlops/ml_tasks/model_store.py`` is the store itself; its errors,
  result types and ``model_directory_sha256`` stay importable;
- builds an ``ActivationStore`` or an ``Activation``, which writing an activation takes
  (``src/shiro_mlops/data/activation_store.py`` rebuilds the rows it reads);
- builds a ``Reconciler`` or calls ``load_serving_state``
  (``src/shiro_mlops/ml_tasks/serving_state.py`` calls it in ``load_serving_states``, which
  only the offline check of the shipped files uses).
"""

import ast

import pytest

from tests.source_scan import SRC_DIR, scan_sources

MODEL_VERSIONS = "src/shiro_mlops/ml_tasks/model_versions.py"
STORE_MODULES = {"src/shiro_mlops/ml_tasks/model_store.py", MODEL_VERSIONS}
STORE_MODULE = "shiro_mlops.ml_tasks.model_store"
# 已不存在的名稱：#536 的第一條驗收條件點名它們，留在清單裡，加回來時其他 module 仍不能使用。
RETIRED_NAMES = frozenset({"root_for", "delete_model"})
STORE_NAMES = RETIRED_NAMES | {
    "ModelStore",
    "task_directory",
    "model_directory",
    "shared_lock",
    "verified_directory",
    "load_model_with_sha256",
    "save_model",
    "store_directory",
}
# LightGBM Booster 也有 save_model 方法；存放的 save_model 是函式，由 import 與 module 屬性兩條規則涵蓋。
STORE_ATTRIBUTES = (STORE_NAMES - {"save_model"}) | {"root", "handoffs_root", "activations"}
CALLED_ONLY_IN = {
    "ActivationStore": {MODEL_VERSIONS},
    "Activation": {MODEL_VERSIONS, "src/shiro_mlops/data/activation_store.py"},
    "Reconciler": {MODEL_VERSIONS},
    "load_serving_state": {MODEL_VERSIONS, "src/shiro_mlops/ml_tasks/serving_state.py"},
}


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


def _guarded_calls(source: str) -> list[str]:
    """Each call of a name in ``CALLED_ONLY_IN``, under whatever name it was imported."""
    tree = ast.parse(source)
    imported = {
        alias.asname or alias.name: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = (
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else imported.get(ast.unparse(node.func), ast.unparse(node.func))
        )
        if called in CALLED_ONLY_IN:
            found.append(called)
    return found


def test_only_model_versions_reaches_into_the_model_store() -> None:
    users = scan_sources(SRC_DIR, lambda path, source: _store_uses(source))

    assert {path: uses for path, uses in users.items() if path not in STORE_MODULES} == {}


@pytest.mark.parametrize(
    "source",
    [
        "from shiro_mlops.ml_tasks.model_store import ModelStore",
        "from shiro_mlops.ml_tasks.model_versions import ModelStore",
        "from .model_store import model_directory as where",
        "from shiro_mlops.ml_tasks.model_store import shared_lock",
        "from shiro_mlops.ml_tasks.model_store import verified_directory",
        "from shiro_mlops.ml_tasks.model_store import load_model_with_sha256",
        "from shiro_mlops.ml_tasks import model_store\nmodel_store.load_model_with_sha256(r, t, s)",
        "if TYPE_CHECKING:\n    from shiro_mlops.ml_tasks.model_store import ModelStore\n",
        "from shiro_mlops.ml_tasks import model_store\nmodel_store.save_model(root, task_id, model)",
        "from . import model_store as files\nfiles.save_model(root, task_id, model)",
        "import shiro_mlops.ml_tasks.model_store\nshiro_mlops.ml_tasks.model_store.save_model(r, t, m)",
        "import shiro_mlops.ml_tasks.model_store as files\nfiles.ModelStore(root)",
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
        "from shiro_mlops.ml_tasks.model_store import ModelNotStoredError, model_directory_sha256",
        "from shiro_mlops.ml_tasks import model_store\nmodel_store.model_directory_sha256(path)",
        "self.booster.save_model(str(directory / MODEL_FILE))",
        "open_model_versions(engine, models_root=a, handoffs_root=b, serving_dir=c)",
        "def replay(activations):\n    return activations.history(task_id)",
        "models.store_handoff(task_id, source)",
        "x = 'ModelStore'",
    ],
)
def test_the_scan_allows_the_entry_and_the_stores_results(source: str) -> None:
    assert _store_uses(source) == []


def test_activations_are_written_and_desired_states_judged_only_by_model_versions() -> None:
    callers = scan_sources(SRC_DIR, lambda path, source: _guarded_calls(source))
    called_in = {
        name: {path for path, calls in callers.items() if name in calls} for name in CALLED_ONLY_IN
    }

    assert called_in == CALLED_ONLY_IN


@pytest.mark.parametrize(
    ("source", "called"),
    [
        ("ActivationStore(engine).append(row)", "ActivationStore"),
        (
            "from shiro_mlops.data.activation_store import ActivationStore as Rows\nRows(engine)",
            "ActivationStore",
        ),
        ("activation_store.Activation(task_id=task_id)", "Activation"),
        ("Reconciler(directory_of)", "Reconciler"),
        ("reconciler.Reconciler(directory_of).decide(task, desired, versions)", "Reconciler"),
        ("load_serving_state(settings.serving_dir, task_id)", "load_serving_state"),
        ("serving_state.load_serving_state(directory, task_id)", "load_serving_state"),
    ],
)
def test_the_scan_finds_a_guarded_call(source: str, called: str) -> None:
    assert _guarded_calls(source) == [called]


@pytest.mark.parametrize(
    "source",
    [
        "from shiro_mlops.data.activation_store import ActivationStore",
        "def platform_model(task_id, *, activations: ActivationStore): ...",
        "cast(ActivationStore, read)",
        "load_serving_states(directory)",
        "models.desired_state(task_id)",
        "models.reconcile(task)",
    ],
)
def test_the_scan_allows_naming_the_store_and_asking_model_versions(source: str) -> None:
    assert _guarded_calls(source) == []
