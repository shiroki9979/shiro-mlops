"""ADR-0021 §4: the notification code imports only the standard library and the AWS SDK.

The direct imports of every module are scanned, and a fresh interpreter that imports the whole
subpackage from just its own files and the top-level ``shiro_mlops/__init__.py``, which is all the
forwarding Lambda gets, must end up without the platform's dependencies.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from tests.source_scan import SRC_DIR, direct_imports, package_of, scan_sources

PACKAGE = "shiro_mlops.discord"
PACKAGE_DIR = SRC_DIR / "shiro_mlops" / "discord"
MODULES = ("webhook", "alarm_message", "lambda_handler")
NEVER_LOADED = ("pandas", "sqlalchemy", "pydantic", "httpx", "shiro_mlops.core.config")


def _disallowed(name: str) -> bool:
    top = name.split(".")[0]
    if top in sys.stdlib_module_names or top in ("boto3", "botocore"):
        return False
    return name not in {"shiro_mlops", "shiro_mlops.__version__"} and not (
        name == PACKAGE or name.startswith(f"{PACKAGE}.")
    )


def _run(script: str, *flags: str, cwd: Path) -> str:
    return subprocess.run(
        [sys.executable, *flags, "-c", script], capture_output=True, text=True, check=True, cwd=cwd
    ).stdout


def test_modules_import_only_the_standard_library_boto3_and_the_subpackage() -> None:
    offenders = scan_sources(
        PACKAGE_DIR,
        lambda path, source: [
            name for name in direct_imports(source, package_of(path)) if _disallowed(name)
        ],
    )

    assert offenders == {}


def test_the_scan_rejects_the_platform_and_the_fetcher() -> None:
    for name in ("httpx", "pandas", "shiro_mlops.core.config", "shiro_mlops.raw_responses.http"):
        assert _disallowed(name), name
    for name in ("json", "botocore.config", "shiro_mlops.__version__", f"{PACKAGE}.webhook"):
        assert not _disallowed(name), name


def test_a_fresh_interpreter_importing_the_subpackage_loads_none_of_the_platform() -> None:
    script = (
        "import importlib, json, sys\n"
        f"for module in {MODULES!r}:\n"
        f"    importlib.import_module('{PACKAGE}.' + module)\n"
        f"print(json.dumps([m for m in {NEVER_LOADED!r} if m in sys.modules]))\n"
    )

    assert json.loads(_run(script, cwd=SRC_DIR)) == []
    assert {f"{name}.py" for name in MODULES} == {
        path.name for path in PACKAGE_DIR.glob("*.py") if path.name != "__init__.py"
    }


def test_the_handler_loads_from_its_own_files_and_the_top_level_init(tmp_path: Path) -> None:
    bundle = tmp_path / "shiro_mlops"
    bundle.mkdir()
    shutil.copy(SRC_DIR / "shiro_mlops" / "__init__.py", bundle)
    shutil.copytree(PACKAGE_DIR, bundle / "discord", ignore=shutil.ignore_patterns("__pycache__"))
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(tmp_path)!r})\n"
        "from shiro_mlops.discord import lambda_handler\n"
        "print(lambda_handler.__file__)\n"
    )

    assert Path(_run(script, "-I", cwd=tmp_path).strip()).is_relative_to(tmp_path)
