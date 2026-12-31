"""Unit tests for the application settings' environment and storage contracts."""

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from shiro_mlops.core.config import IngestionMode, Settings


def test_settings_rejects_aws_environment() -> None:
    """`aws` 已無部署目標（ADR-0015 §2.2），載入時應拒收。"""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ENVIRONMENT="aws")


def test_feature_parquet_uris_resolve_under_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """舊的 S3 切換設定即使殘留，特徵 Parquet 仍只寫在 DATA_DIR 之下。"""
    monkeypatch.setenv("FEAST_OFFLINE_STORE_TYPE", "s3")
    monkeypatch.setenv("S3_BUCKET_NAME", "stale-bucket")
    cfg = Settings(_env_file=None, DATA_DIR=tmp_path)

    assert cfg.taipower_parquet_uri == str(tmp_path.resolve() / "taipower_features.parquet")
    assert cfg.weather_parquet_uri == str(tmp_path.resolve() / "weather_features.parquet")


def test_timescale_uri_preserves_password_with_url_reserved_characters() -> None:
    """密碼含 @ 或 % 時，連線設定仍須還原出原密碼與正確主機（#245）。"""
    password = "p@ss/#?%40"
    cfg = Settings(_env_file=None, TIMESCALE_PASSWORD=password, TIMESCALE_HOST="db")

    url = make_url(cfg.timescale_uri)

    assert url.password == password
    assert url.host == "db"


@pytest.mark.parametrize(
    ("bucket", "mode", "import_enabled"),
    [
        ("", IngestionMode.DIRECT, False),
        ("raw-responses-bucket", IngestionMode.S3_IMPORT, True),
    ],
)
def test_the_raw_responses_bucket_decides_the_ingestion_mode(
    bucket: str, mode: IngestionMode, import_enabled: bool
) -> None:
    """The bucket name alone decides, so no key is needed to know the mode."""
    cfg = Settings(_env_file=None, RAW_RESPONSES_S3_BUCKET=bucket)

    assert cfg.ingestion_mode is mode
    assert cfg.raw_import_enabled is import_enabled
