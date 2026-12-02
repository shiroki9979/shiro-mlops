"""The static half of the trust boundary: model files are read only by allowed loaders.

ADR-0010 and ADR-0020 §2.7: an artifact is untrusted bytes, so the task types under
``src/shiro_mlops/tasks/types/`` read files only through the allowed loader calls
``json.loads``, ``np.load(..., allow_pickle=False)`` and
``lgb.Booster(model_file=...)``; a path's ``read_text``/``read_bytes`` may only feed
``json.loads`` directly. Nothing in ``src/`` persists models through an MLflow
flavor's ``log_model``/``load_model``. The runtime half, an audit hook refusing
``pickle.find_class`` while artifacts load, lives in the task type conformance suite.
Neither half scans ``lab/``.
"""

from __future__ import annotations

import ast

import pytest

from tests.source_scan import SRC_DIR, scan_sources

TASK_TYPES_DIR = SRC_DIR / "shiro_mlops" / "tasks" / "types"

_PATH = "<path>"
_BUILTIN = "<builtin>"
_READING_FUNCTIONS: dict[str, frozenset[str] | None] = {
    "json": frozenset({"load", "loads"}),
    "numpy": frozenset({"load", "fromfile", "loadtxt", "genfromtxt", "fromregex", "memmap"}),
    "lightgbm": frozenset({"Booster"}),
    "io": frozenset({"open"}),
    "pandas": frozenset(),
    # None: every call into the module reads or executes serialized data.
    "pickle": None,
    "joblib": None,
    "dill": None,
    "cloudpickle": None,
    "marshal": None,
    "shelve": None,
    "torch": None,
    "yaml": None,
}
_READ_PREFIX = "read_"
"""Every ``read_*`` of a module listed above reads a file, as ``pd.read_parquet`` does."""
_PATH_READS = frozenset({"open", "read_text", "read_bytes"})


def _module_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """Names bound to modules, and names bound to functions imported from a module."""
    modules: dict[str, str] = {}
    functions: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                modules[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                functions[alias.asname or alias.name] = (node.module, alias.name)
    return modules, functions


def _called(
    func: ast.expr, modules: dict[str, str], functions: dict[str, tuple[str, str]]
) -> tuple[str, str] | None:
    """``(module, name)`` of a call, ``(<path>, attr)`` for a path read, else ``None``."""
    if isinstance(func, ast.Name):
        if func.id == "open":
            return (_BUILTIN, "open")
        return functions.get(func.id)
    if not isinstance(func, ast.Attribute):
        return None
    if isinstance(func.value, ast.Name) and func.value.id in modules:
        return (modules[func.value.id], func.attr)
    if func.attr in _PATH_READS:
        return (_PATH, func.attr)
    return None


def _keyword(call: ast.Call, name: str) -> ast.keyword | None:
    return next((keyword for keyword in call.keywords if keyword.arg == name), None)


def _is_allowed_loader(called: tuple[str, str], call: ast.Call) -> bool:
    if called == ("json", "loads"):
        return True
    if called == ("numpy", "load"):
        keyword = _keyword(call, "allow_pickle")
        return (
            keyword is not None
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value is False
        )
    if called == ("lightgbm", "Booster"):
        return _keyword(call, "model_file") is not None and _keyword(call, "model_str") is None
    return False


def _reads(called: tuple[str, str]) -> bool:
    module, name = called
    if module in (_PATH, _BUILTIN):
        return True
    top = module.split(".")[0]
    if top not in _READING_FUNCTIONS:
        return False
    names = _READING_FUNCTIONS[top]
    return names is None or name in names or name.startswith(_READ_PREFIX)


def _disallowed_reads(source: str) -> list[int]:
    """Line numbers of file reads that do not go through an allowed loader call."""
    tree = ast.parse(source)
    modules, functions = _module_aliases(tree)
    fed_to_json: set[int] = set()
    offending: list[int] = []
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    for call in calls:
        called = _called(call.func, modules, functions)
        if called == ("json", "loads") and call.args and isinstance(call.args[0], ast.Call):
            fed_to_json.add(id(call.args[0]))
    for call in calls:
        called = _called(call.func, modules, functions)
        if called is None or not _reads(called) or _is_allowed_loader(called, call):
            continue
        if called[0] == _PATH and called[1] != "open" and id(call) in fed_to_json:
            continue
        offending.append(call.lineno)
    return offending


def test_task_types_read_files_only_through_allowed_loaders() -> None:
    assert scan_sources(TASK_TYPES_DIR, lambda path, source: _disallowed_reads(source)) == {}


@pytest.mark.parametrize(
    "source",
    [
        "import pickle\npickle.loads(data)",
        "from pickle import load\nload(handle)",
        "import joblib\njoblib.load(path)",
        "import numpy as np\nnp.load(path)",
        "import numpy as np\nnp.load(path, allow_pickle=True)",
        "from numpy import load\nload(path)",
        "import lightgbm as lgb\nlgb.Booster(model_str=text)",
        "import json\njson.load(handle)",
        "import pandas as pd\npd.read_parquet(path)",
        "import torch\ntorch.load(path)",
        "open(path).read()",
        "data = path.read_bytes()",
        "text = (directory / 'model.txt').read_text()",
        "with path.open() as handle:\n    pass",
        "import json\njson.loads(path.open().read())",
    ],
)
def test_the_reader_scan_rejects_reads_outside_the_allowed_loaders(source: str) -> None:
    assert _disallowed_reads(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import json\njson.loads((directory / 'metadata.json').read_text(encoding='utf-8'))",
        "import numpy as np\nnp.load(path, allow_pickle=False)",
        "import lightgbm as lgb\nlgb.Booster(model_file=str(path))",
        "import numpy as np\nnp.savez(path, weights=values)\nnp.zeros(3)",
        "import lightgbm as lgb\nlgb.LGBMRegressor(n_estimators=10)",
        "path.write_text(text)",
        "model.load(directory, declaration)",
    ],
)
def test_the_reader_scan_allows_the_allowed_loaders_and_non_reads(source: str) -> None:
    assert _disallowed_reads(source) == []


_MLFLOW_PERSISTENCE = frozenset({"log_model", "load_model"})


def _mlflow_flavor_persistence(source: str) -> list[int]:
    """Line numbers of ``log_model``/``load_model`` calls reached through an MLflow module."""
    tree = ast.parse(source)
    modules, functions = _module_aliases(tree)
    mlflow_names = {name for name, module in modules.items() if module.startswith("mlflow")} | {
        name
        for name, (module, _) in functions.items()
        if module.startswith("mlflow") and name not in _MLFLOW_PERSISTENCE
    }
    offending: list[int] = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        func = call.func
        if isinstance(func, ast.Name):
            imported = functions.get(func.id)
            if imported and imported[0].startswith("mlflow") and imported[1] in _MLFLOW_PERSISTENCE:
                offending.append(call.lineno)
            continue
        if not isinstance(func, ast.Attribute) or func.attr not in _MLFLOW_PERSISTENCE:
            continue
        root = func.value
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and root.id in mlflow_names:
            offending.append(call.lineno)
    return offending


def test_src_never_persists_models_through_an_mlflow_flavor() -> None:
    assert scan_sources(SRC_DIR, lambda path, source: _mlflow_flavor_persistence(source)) == {}


@pytest.mark.parametrize(
    "source",
    [
        "import mlflow\nmlflow.sklearn.log_model(model, 'model')",
        "import mlflow.lightgbm\nmlflow.lightgbm.load_model(uri)",
        "from mlflow import pyfunc\npyfunc.load_model(uri)",
        "from mlflow.lightgbm import log_model\nlog_model(booster, 'model')",
        "import mlflow as ml\nml.pyfunc.log_model('model', python_model=wrapper)",
    ],
)
def test_the_mlflow_scan_rejects_flavor_persistence(source: str) -> None:
    assert _mlflow_flavor_persistence(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import mlflow\nmlflow.log_metric('rmse', 1.0)",
        "from mlflow import MlflowClient\nMlflowClient().log_artifact(run, path)",
        "from shiro_mlops.tasks.model_store import load_model\nload_model(root, task)",
        "model_store.load_model(root, task)",
    ],
)
def test_the_mlflow_scan_allows_tracking_and_the_model_store(source: str) -> None:
    assert _mlflow_flavor_persistence(source) == []


def _np_load_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Return the names bound to the numpy module and to ``numpy.load`` itself."""
    numpy_aliases: set[str] = set()
    load_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            numpy_aliases.update(
                alias.asname or alias.name for alias in node.names if alias.name == "numpy"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "numpy" and node.level == 0:
            load_aliases.update(
                alias.asname or alias.name for alias in node.names if alias.name == "load"
            )
    return numpy_aliases, load_aliases


def _passes_allow_pickle_false(call: ast.Call) -> bool:
    return any(
        keyword.arg == "allow_pickle"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is False
        for keyword in call.keywords
    )


def _np_load_calls_without_allow_pickle_false(source: str) -> list[int]:
    """Return the line numbers of ``np.load`` calls lacking keyword ``allow_pickle=False``."""
    tree = ast.parse(source)
    numpy_aliases, load_aliases = _np_load_names(tree)
    offending_lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_np_load = (
            isinstance(func, ast.Attribute)
            and func.attr == "load"
            and isinstance(func.value, ast.Name)
            and func.value.id in numpy_aliases
        ) or (isinstance(func, ast.Name) and func.id in load_aliases)
        if is_np_load and not _passes_allow_pickle_false(node):
            offending_lines.append(node.lineno)
    return offending_lines


def test_src_np_load_always_disables_pickle() -> None:
    offenders = scan_sources(
        SRC_DIR, lambda path, source: _np_load_calls_without_allow_pickle_false(source)
    )

    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        "import numpy as np\nnp.load('a.npz')",
        "import numpy as np\nnp.load('a.npz', allow_pickle=True)",
        "import numpy as np\nnp.load('a.npz', None, False)",
        "import numpy as np\nnp.load('a.npz', **options)",
        "import numpy as np\nflag = False\nnp.load('a.npz', allow_pickle=flag)",
        "import numpy\nnumpy.load('a.npz')",
        "import numpy as xp\nxp.load('a.npz')",
        "from numpy import load\nload('a.npz')",
        "from numpy import load as np_load\nnp_load('a.npz')",
        "import numpy as np\ndef read(path):\n    with np.load(path) as arrays:\n        return arrays",
    ],
)
def test_np_load_scan_rejects_call_without_keyword_allow_pickle_false(source: str) -> None:
    assert _np_load_calls_without_allow_pickle_false(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import numpy as np\nnp.load('a.npz', allow_pickle=False)",
        "import numpy as np\nnp.load('a.npz', mmap_mode='r', allow_pickle=False)",
        "from numpy import load\nload('a.npz', allow_pickle=False)",
        "import json\njson.load(handle)",
        "import numpy as np\nnp.save('a.npy', values)",
        "x = 'np.load(path)'",
    ],
)
def test_np_load_scan_allows_explicit_allow_pickle_false_and_other_loads(source: str) -> None:
    assert _np_load_calls_without_allow_pickle_false(source) == []
