"""Reading what was imported never needs the AWS SDK (ADR-0021 §2.2)."""

import subprocess
import sys

import pytest

from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_responses.sources import load_sources
from tests.source_scan import SRC_DIR, direct_imports, package_of, scan_sources

RAW_IMPORT = "shiro_mlops.raw_import"
READS_ONLY_THE_DATABASE = (f"{RAW_IMPORT}.status", f"{RAW_IMPORT}.ledger")
"""What a request may load of the import package: the states and the ledger it left."""


def _able_to_import(name: str) -> bool:
    inside = name.startswith(f"{RAW_IMPORT}.")
    return inside and not name.startswith(READS_ONLY_THE_DATABASE)


def test_only_the_s3_module_loads_the_aws_sdk() -> None:
    """Services and operations read the ledger and states; the importer is handed its source."""
    program = (
        "import sys\n"
        "import shiro_mlops.raw_import.importer, shiro_mlops.raw_import.ledger\n"
        "import shiro_mlops.raw_import.status, shiro_mlops.raw_import.ingestion_tables\n"
        "print([name for name in ('boto3', 'botocore') if name in sys.modules])\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "[]"


def test_every_source_of_the_source_list_declares_its_import() -> None:
    assert list(SOURCE_IMPORTS) == list(load_sources())


@pytest.mark.parametrize("package", ["service", "tasks", "features", "data", "core"])
def test_no_module_a_request_runs_through_can_start_an_import(package: str) -> None:
    """ADR-0021 §2.5: on-demand requests never import, not even from a function-level import."""
    offenders = scan_sources(
        SRC_DIR / "shiro_mlops" / package,
        lambda path, source: [
            name for name in direct_imports(source, package_of(path)) if _able_to_import(name)
        ],
    )

    assert offenders == {}


def test_the_api_loads_nothing_that_can_start_an_import() -> None:
    program = (
        "import sys\n"
        "import shiro_mlops.service.api\n"
        f"print(*sorted(name for name in sys.modules if name.startswith({RAW_IMPORT + '.'!r})))\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )

    loaded = result.stdout.split()
    assert f"{RAW_IMPORT}.status" in loaded
    assert [name for name in loaded if _able_to_import(name)] == []


def test_the_scan_tells_reading_the_import_state_from_importing() -> None:
    for name in ("importer.import_raw_responses", "run_start", "s3", "object_sources", "cli"):
        assert _able_to_import(f"{RAW_IMPORT}.{name}"), name
    for name in ("status.read_import_records", "ledger"):
        assert not _able_to_import(f"{RAW_IMPORT}.{name}"), name
