"""ADR-0021 §4: the fetcher imports only the standard library and the AWS SDK.

The direct imports of every module are scanned, and a fresh interpreter that imports the whole
subpackage must end up without the platform's dependencies. The subpackage must also run from
just its own files and the top-level ``shiro_mlops/__init__.py``, which is all the Lambda gets.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from tests.source_scan import SRC_DIR, direct_imports, package_of, scan_sources

PACKAGE = "shiro_mlops.raw_responses"
PACKAGE_DIR = SRC_DIR / "shiro_mlops" / "raw_responses"
# mypy_boto3_s3 is the boto3 type stub, imported only under TYPE_CHECKING; the fresh-interpreter
# test below proves it is never loaded at run time.
ALLOWED_THIRD_PARTY = ("boto3", "botocore", "mypy_boto3_s3")
NEVER_LOADED = (
    "pandas",
    "sqlalchemy",
    "pydantic",
    "httpx",
    "defusedxml",
    "mypy_boto3_s3",
    "shiro_mlops.core.config",
)


def _disallowed(name: str) -> bool:
    top = name.split(".")[0]
    if top in sys.stdlib_module_names or top in ALLOWED_THIRD_PARTY:
        return False
    return name not in {"shiro_mlops", "shiro_mlops.__version__"} and not (
        name == PACKAGE or name.startswith(f"{PACKAGE}.")
    )


def _modules() -> list[str]:
    return [
        f"{PACKAGE}.{path.stem}" if path.stem != "__init__" else PACKAGE
        for path in sorted(PACKAGE_DIR.glob("*.py"))
        if path.stem != "__main__"
    ]


def test_modules_import_only_the_standard_library_boto3_and_the_subpackage() -> None:
    offenders = scan_sources(
        PACKAGE_DIR,
        lambda path, source: [
            name for name in direct_imports(source, package_of(path)) if _disallowed(name)
        ],
    )

    assert offenders == {}


def test_the_scan_rejects_platform_and_third_party_imports() -> None:
    for name in ("pandas", "httpx.Client", "shiro_mlops.core.config", "shiro_mlops.data", "lab"):
        assert _disallowed(name), name
    for name in ("json", "xml.etree.ElementTree", "botocore.exceptions", "shiro_mlops.__version__"):
        assert not _disallowed(name), name


def test_a_fresh_interpreter_importing_the_subpackage_loads_none_of_the_platform() -> None:
    script = (
        "import importlib, json, sys\n"
        f"for module in {_modules()!r}:\n"
        "    importlib.import_module(module)\n"
        f"print(json.dumps(sorted(m for m in {list(NEVER_LOADED)!r} if m in sys.modules)))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, cwd=SRC_DIR
    )

    assert json.loads(completed.stdout) == []


def test_the_subpackage_runs_from_its_own_files_and_the_top_level_init(tmp_path: Path) -> None:
    bundle = tmp_path / "shiro_mlops"
    bundle.mkdir()
    shutil.copy(SRC_DIR / "shiro_mlops" / "__init__.py", bundle / "__init__.py")
    shutil.copytree(
        PACKAGE_DIR, bundle / "raw_responses", ignore=shutil.ignore_patterns("__pycache__")
    )
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(tmp_path)!r})\n"
        "import shiro_mlops\n"
        "from shiro_mlops.raw_responses.lambda_handler import handler\n"
        "from shiro_mlops.raw_responses.sources import load_sources\n"
        "print(shiro_mlops.__file__)\n"
        "print(len(load_sources()))\n"
    )

    completed = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, check=True
    )

    origin, count = completed.stdout.split()
    assert Path(origin).is_relative_to(tmp_path)
    assert count == "6"
