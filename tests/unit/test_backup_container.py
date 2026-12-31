"""The Dagster container can back up: pg_dump of the server's major version, and its settings."""

import re
from pathlib import Path

import yaml

DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker"


def _services() -> dict[str, dict]:
    compose = (DOCKER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    return yaml.safe_load(compose)["services"]


def test_pg_dump_has_the_major_version_of_the_database_image() -> None:
    """An older pg_dump refuses the server; a newer one writes dumps its pg_restore may not read."""
    dockerfile = (DOCKER_DIR / "Dockerfile.dagster").read_text(encoding="utf-8")
    server = re.search(r":[^@]*-pg(\d+)@", _services()["postgres"]["image"])
    client = re.search(r"^FROM postgres:(\d+)\.[^@\s]+@\S+ AS postgres-client$", dockerfile, re.M)
    copied = re.search(
        r"^COPY --from=postgres-client /usr/lib/postgresql/(\d+)/bin/pg_dump ", dockerfile, re.M
    )

    assert server and client and copied
    assert client[1] == copied[1] == server[1]


def test_the_dagster_container_receives_the_backup_settings() -> None:
    environment = _services()["dagster-webserver"]["environment"]

    for name in ("BACKUP_S3_BUCKET", "DATA_AWS_ACCESS_KEY_ID", "DATA_AWS_SECRET_ACCESS_KEY"):
        assert environment.get(name) == f"${{{name}:-}}"
