"""Configuration settings with Pydantic."""

from __future__ import annotations

import json
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

if TYPE_CHECKING:
    from shiro_mlops.data.cwa_client import CWALocation


class IngestionMode(StrEnum):
    """How ingested data reaches this stack's database (ADR-0021 §2.8).

    It decides which ingestion jobs and schedules are registered, whether the assets that fetch
    from the external sources may run, and which schedules the smoke check expects.
    """

    DIRECT = "direct_ingestion"
    """The ingestion assets fetch from the external sources and write what they receive."""

    S3_IMPORT = "s3_import"
    """Only the import writes ingested data, from the raw responses in S3."""


class Settings(BaseSettings):
    """Application settings for the local stack and the offline test suite."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Environment
    ENVIRONMENT: Literal["local", "test"] = "local"

    # WHY-NOT(REPO_ROOT): relative, it resolves against the working directory, which is the repo
    # root for local runs and tests; containers start elsewhere (Dagster in /dagster_home), so
    # docker/docker-compose.yml sets the mounted worktree, /workspace.
    REPO_ROOT: Path = Path(".")

    @property
    def tasks_dir(self) -> Path:
        """Directory of the ML task configs, ``tasks/<task_id>.toml`` (ADR-0019)."""
        return self.REPO_ROOT / "tasks"

    @property
    def serving_dir(self) -> Path:
        """Directory of the desired-state files, ``serving/<task_id>.toml`` (ADR-0020 §2.4)."""
        return self.REPO_ROOT / "serving"

    # WHY-NOT(IMAGE_DEPENDENCIES_SHA256_FILE): None skips the startup dependency check. Only the
    # API and Dagster images (docker/Dockerfile.api, docker/Dockerfile.dagster) set it; elsewhere
    # the worktree's own uv sync installed the packages, so there is nothing to compare.
    IMAGE_DEPENDENCIES_SHA256_FILE: Path | None = None

    # Storage paths
    DATA_DIR: Path = Path("data")

    @property
    def taipower_parquet_uri(self) -> str:
        """Return the local path of the Taipower feature Parquet under DATA_DIR."""
        return str((self.DATA_DIR / "taipower_features.parquet").resolve())

    @property
    def weather_parquet_uri(self) -> str:
        """Return the local path of the CWA weather feature Parquet under DATA_DIR."""
        return str((self.DATA_DIR / "weather_features.parquet").resolve())

    @property
    def models_dir(self) -> Path:
        """Root of the platform models, ``<task_id>/<sha256>/`` under it (ADR-0020 §2.6)."""
        return self.DATA_DIR / "models"

    @property
    def handoffs_dir(self) -> Path:
        """Root of the handoff packages, laid out as the platform models are (ADR-0020 §2.6)."""
        return self.DATA_DIR / "handoffs"

    @property
    def monitoring_dir(self) -> Path:
        """Directory of the latest monitoring report of each task, ``<task_id>.json``, read by the API."""
        return self.DATA_DIR / "monitoring"

    @property
    def published_dir(self) -> Path:
        """Local directory of the Forecast View's published JSON, served under ``/published/``."""
        return self.DATA_DIR / "published"

    @property
    def raw_responses_dir(self) -> Path:
        """Root of the local raw responses, each at its object key (ADR-0021 §2.4)."""
        return self.DATA_DIR / "raw-responses"

    # Forecast View export upload (ADR-0015 §2.3). An empty bucket exports locally only.
    FORECAST_VIEW_S3_BUCKET: str = ""
    # The dedicated upload user's key; empty values leave boto3 to its default credential chain.
    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: SecretStr = SecretStr("")
    # The bucket's region: Terraform's aws_region variable (infra/terraform/variables.tf), whose
    # aws_region output this must equal. Keep the default in sync with that variable's default.
    AWS_DEFAULT_REGION: str = "ap-northeast-1"

    # WHY-NOT(RAW_RESPONSES_S3_BUCKET): AWS_DEFAULT_REGION signs for this bucket and the next one
    # too, so it must also equal the region in infra/terraform/data/main.tf.
    RAW_RESPONSES_S3_BUCKET: str = ""
    """Bucket the raw-response import reads (ADR-0021 §2.4); empty means this stack uses no S3."""
    BACKUP_S3_BUCKET: str = ""
    """Bucket the on-prem backup writes (ADR-0021 §2.7); empty means no backup, not a failure."""
    # WHY-NOT(DATA_AWS_ACCESS_KEY_ID): separate from AWS_ACCESS_KEY_ID, which may only upload the
    # Forecast View. Empty is an error once a data bucket is set, never boto3's default chain
    # (src/shiro_mlops/core/data_layer_s3.py).
    DATA_AWS_ACCESS_KEY_ID: str = ""
    DATA_AWS_SECRET_ACCESS_KEY: SecretStr = SecretStr("")
    # WHY-NOT(SUCCESS_SIGNALS_ENABLED): its own switch, not derived from the buckets. A second
    # stack with the host's buckets and key would otherwise signal success while the host is down.
    SUCCESS_SIGNALS_ENABLED: bool = False
    """Whether a successful import or backup is reported to CloudWatch (ADR-0021 §2.9)."""

    @property
    def ingestion_mode(self) -> IngestionMode:
        """This stack's ingestion mode: the one place that judges the bucket setting.

        It needs no key and builds no client.
        """
        return IngestionMode.S3_IMPORT if self.RAW_RESPONSES_S3_BUCKET else IngestionMode.DIRECT

    @property
    def raw_import_enabled(self) -> bool:
        """Whether this stack's operations import raw responses before reading ingested data.

        Derived from the ingestion mode. The import command runs either way.
        """
        return self.ingestion_mode is not IngestionMode.DIRECT

    # MLflow
    MLFLOW_TRACKING_URI: str = "http://localhost:5001"

    # Feast Feature Store
    FEAST_REPO_PATH: Path = Path("src/shiro_mlops/features")
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str | None = None

    # External APIs
    CWA_API_KEY: str = ""
    CWA_LOCATION_ALLOWLIST: str = ""
    TAIPOWER_SUPPLY_DEMAND_API_URL: str = (
        "https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json"
    )
    TAIPOWER_REGIONAL_SUPPLY_DEMAND_API_URL: str = (
        "https://service.taipower.com.tw/data/opendata/apply/file/d006019/001.csv"
    )
    TAIPOWER_UNIT_GENERATION_API_URL: str = (
        "https://service.taipower.com.tw/data/opendata/apply/file/d006001/001.json"
    )

    # Nationwide hourly actual load derived from regional snapshots (ADR-0008)
    HOURLY_LOAD_MIN_SAMPLES: PositiveInt = 4
    HOURLY_LOAD_RECOMPUTE_HOURS: PositiveInt = 3
    HOURLY_LOAD_CATCHUP_MAX_HOURS: PositiveInt = 168

    # API Serving
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    MODEL_POLL_INTERVAL_SECONDS: float = 30.0
    # WHY-NOT(API_BASE_URL): not 127.0.0.1; the smoke check runs in the Dagster container and
    # reaches the API by its compose service name.
    API_BASE_URL: str = "http://api:8000"
    DATA_EXPLORER_ENABLED: bool = False

    # TimescaleDB / Operational Time-Series Store
    TIMESCALE_HOST: str = "localhost"
    TIMESCALE_PORT: int = 5432
    TIMESCALE_DB: str = "shiro_timeseries"
    TIMESCALE_USER: str = "postgres"
    TIMESCALE_PASSWORD: str = "postgrespassword"

    @property
    def cwa_locations(self) -> dict[str, CWALocation]:
        """Return the configured CWA location catalog or its safe defaults."""
        from shiro_mlops.data.cwa_client import DEFAULT_CWA_LOCATIONS, CWALocation

        if not self.CWA_LOCATION_ALLOWLIST.strip():
            return DEFAULT_CWA_LOCATIONS.copy()
        try:
            raw = json.loads(self.CWA_LOCATION_ALLOWLIST)
        except json.JSONDecodeError as exc:
            raise ValueError("CWA_LOCATION_ALLOWLIST must be valid JSON") from exc
        if not isinstance(raw, dict):
            raise ValueError("CWA_LOCATION_ALLOWLIST must be a JSON object")
        locations: dict[str, CWALocation] = {}
        for alias, values in raw.items():
            if not isinstance(values, dict):
                raise ValueError(f"CWA location {alias!r} must be an object")
            try:
                locations[str(alias)] = CWALocation(
                    alias=str(alias),
                    station_id=str(values["station_id"]),
                    geocode=str(values["geocode"]),
                )
            except KeyError as exc:
                raise ValueError(f"CWA location {alias!r} is missing {exc.args[0]}") from exc
        if not locations:
            raise ValueError("CWA_LOCATION_ALLOWLIST cannot be empty")
        return locations

    # WHY-NOT(timescale_uri): SQLAlchemy 2.1 起裸 postgresql:// 改用 psycopg（v3），
    # 專案只裝 psycopg2-binary，不指名 driver 則升級後連 TimescaleDB 會 ModuleNotFoundError
    @property
    def timescale_uri(self) -> str:
        """Return the PostgreSQL/TimescaleDB connection URI.

        ``URL.create`` escapes the credentials, so a password holding ``@`` or ``%``
        still renders a URI that parses back to the same password and host.
        """
        return URL.create(
            drivername="postgresql+psycopg2",
            username=self.TIMESCALE_USER,
            password=self.TIMESCALE_PASSWORD,
            host=self.TIMESCALE_HOST,
            port=self.TIMESCALE_PORT,
            database=self.TIMESCALE_DB,
        ).render_as_string(hide_password=False)


settings = Settings()
