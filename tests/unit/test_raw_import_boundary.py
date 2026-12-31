"""Reading what was imported never needs the AWS SDK (ADR-0021 §2.2)."""

import subprocess
import sys

from shiro_mlops.raw_import.declarations import SOURCE_IMPORTS
from shiro_mlops.raw_responses.sources import load_sources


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
