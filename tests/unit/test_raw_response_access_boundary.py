"""ADR-0021 §4: only the import reads S3; operations and requests read what it put in the database.

The scan covers every package but the two that define and import raw responses. It sees direct
imports of the AWS SDK, whichever service they are for, and of those packages' S3 modules, so an
exception is a module with such an import of its own, listed with what it uses it for.
"""

import subprocess
import sys

import pytest

from tests.source_scan import REPO_ROOT, SRC_DIR, forbidden_imports, package_of, scan_sources

PLATFORM = SRC_DIR / "shiro_mlops"
RAW_RESPONSE_PACKAGES = ("src/shiro_mlops/raw_import/", "src/shiro_mlops/raw_responses/")
S3_ACCESS = (
    "boto3",
    "botocore",
    "mypy_boto3_s3",
    "shiro_mlops.raw_import.s3",
    "shiro_mlops.raw_import.object_sources",
    "shiro_mlops.raw_responses.s3",
)
EXCEPTIONS = {
    # 由人執行的歷史回填（ADR-0021 §2.10），只列出原始回應、讀取其中繼資料與新增，不供任何操作讀取。
    "src/shiro_mlops/raw_backfill/targets.py",
    # 建立資料層身分的 S3 client，本身不發請求；匯入與備份都用它。
    "src/shiro_mlops/core/data_layer_s3.py",
    # 只列出與新增備份 bucket 的物件（ADR-0021 §2.7），不讀任何原始回應。
    "src/shiro_mlops/backup.py",
    # 只上傳預報檢視到它自己的公開 bucket（ADR-0015），不讀任何原始回應。
    "src/shiro_mlops/core/forecast_view_publisher.py",
    # 只把匯入與備份的成功訊號送到 CloudWatch（ADR-0021 §2.9），不碰 S3。
    "src/shiro_mlops/core/success_signals.py",
    # 在雲端轉送通知的 Lambda，只以 SSM 讀 Discord webhook 的網址（ADR-0021 §2.9），不碰 S3。
    "src/shiro_mlops/discord/lambda_handler.py",
}
IMPORTER = "shiro_mlops.raw_import.importer"
RUN_START = "shiro_mlops.raw_import.run_start"
IMPORT_BEFORE_READING = "shiro_mlops.pipelines.run_start_import.import_before_reading"
OPERATIONS_THAT_IMPORT = {
    "src/shiro_mlops/pipelines/assets.py",
    "src/shiro_mlops/pipelines/handoff_evaluation.py",
    "src/shiro_mlops/pipelines/issued_forecast.py",
    "src/shiro_mlops/pipelines/task_pipelines.py",
}
"""The derivation, the hand-off evaluation, issuing, and training with monitoring; no other run."""


def _modules_importing(*forbidden: str) -> dict[str, list[str]]:
    found = scan_sources(
        PLATFORM, lambda path, source: forbidden_imports(source, package_of(path), forbidden)
    )
    return {
        path: names for path, names in found.items() if not path.startswith(RAW_RESPONSE_PACKAGES)
    }


def test_only_the_import_and_the_named_exceptions_reach_s3() -> None:
    offenders = _modules_importing(*S3_ACCESS)

    assert {path: names for path, names in offenders.items() if path not in EXCEPTIONS} == {}
    assert all((REPO_ROOT / path).is_file() for path in EXCEPTIONS)
    assert EXCEPTIONS <= offenders.keys(), "an exception no longer needed is removed"


def test_operations_import_only_through_the_shared_entry() -> None:
    assert _modules_importing(IMPORTER) == {}


def test_only_the_five_operations_import_at_their_start() -> None:
    """The track record, the Forecast View export and the reconciler read no ingested table."""
    assert set(_modules_importing(IMPORT_BEFORE_READING)) == OPERATIONS_THAT_IMPORT


def test_outside_the_pipelines_only_the_data_freeze_imports() -> None:
    """It runs on the host, without Dagster, so it calls the shared entry itself."""
    outside = {
        path
        for path in _modules_importing(RUN_START)
        if not path.startswith("src/shiro_mlops/pipelines/")
    }

    assert outside == {"src/shiro_mlops/freeze.py"}


@pytest.mark.parametrize("package", ["service", "tasks", "data", "features"])
def test_no_request_or_task_code_can_start_an_import(package: str) -> None:
    prefix = f"src/shiro_mlops/{package}/"

    assert not [path for path in _modules_importing(RUN_START) if path.startswith(prefix)]


def test_serving_requests_never_loads_the_import() -> None:
    """``/predict`` and ``/ready`` answer from the database, whatever the import state."""
    program = (
        "import sys\n"
        "import shiro_mlops.service.api\n"
        f"loaded = [name for name in ({IMPORTER!r}, {RUN_START!r}, 'shiro_mlops.raw_import.s3')"
        " if name in sys.modules]\n"
        "print(loaded)\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True, cwd=REPO_ROOT
    )

    assert result.stdout.strip() == "[]"


@pytest.mark.parametrize(
    "source",
    [
        "import boto3",
        "from botocore.client import Config",
        "from shiro_mlops.raw_import.s3 import object_source_from_settings",
        "from shiro_mlops.raw_import import s3",
        "def later():\n    from shiro_mlops.raw_import.object_sources import LocalDirectory",
    ],
)
def test_the_scan_flags_reaching_s3(source: str) -> None:
    assert forbidden_imports(source, "shiro_mlops.pipelines", S3_ACCESS)
