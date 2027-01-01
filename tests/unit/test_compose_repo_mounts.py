"""Unit tests for how docker/docker-compose.yml exposes the repository to containers (#466)."""

import re
from pathlib import Path

import yaml

DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker"
COMPOSE_FILE = DOCKER_DIR / "docker-compose.yml"
DAGSTER_DOCKERFILE = DOCKER_DIR / "Dockerfile.dagster"


def _services() -> dict[str, dict]:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))["services"]


def _bind_mounts(service: dict) -> dict[str, tuple[str, str]]:
    """Map each short-syntax bind mount's source to (container path, mode)."""
    mounts = {}
    for volume in service.get("volumes", []):
        source, target, *mode = volume.split(":")
        if source.startswith("."):
            mounts[source] = (target, mode[0] if mode else "rw")
    return mounts


def test_no_container_can_write_the_repository_root() -> None:
    """容器可寫入 repo 時，被利用的程式碼能改 .git/hooks、src/ 與 .env，主機下次執行就會跑到。"""
    repo_mounts = {
        name: _bind_mounts(service)[".."]
        for name, service in _services().items()
        if ".." in _bind_mounts(service)
    }
    assert {"api", "dagster-webserver"} <= set(repo_mounts)
    assert {mode for _, mode in repo_mounts.values()} == {"ro"}, repo_mounts


def test_dagster_writes_only_the_data_directory() -> None:
    """Dagster 只寫 DATA_DIR：data/ 在唯讀的 repo 之上另掛為可寫，DATA_DIR 指向它。"""
    service = _services()["dagster-webserver"]
    writable = {
        source: target for source, (target, mode) in _bind_mounts(service).items() if mode != "ro"
    }
    assert writable == {"../data": "/workspace/data"}
    assert service["environment"]["DATA_DIR"] == "/workspace/data"


def test_dagster_does_not_try_to_write_bytecode_into_the_read_only_source() -> None:
    """原始碼唯讀時 Python 寫 __pycache__ 必定失敗；不寫入，也不因日後改回可寫而寫進主機。"""
    environment = _services()["dagster-webserver"]["environment"]
    assert str(environment.get("PYTHONDONTWRITEBYTECODE")) == "1"


def test_dagster_image_ships_compiled_dependencies() -> None:
    """不寫 .pyc 時，每個 run 與 step 的子程序都要重新編譯 site-packages；相依須在建置時就編譯。"""
    shell = DAGSTER_DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    installs = re.findall(r"uv pip install\b([^&\n]*-r [^&\n]*)", shell)
    assert len(installs) == 1, f"expected one requirements install, found {installs}"
    assert "--compile-bytecode" in installs[0].split()


def test_only_dagster_gets_the_data_layer_key_and_the_api_the_bucket_name() -> None:
    """The API judges whether importing is enabled but never reads S3 (ADR-0021 §2.2)."""
    services = _services()
    settings = {
        name: {
            variable
            for variable in service.get("environment", {})
            if variable.startswith(("RAW_RESPONSES_", "DATA_AWS_"))
        }
        for name, service in services.items()
    }

    assert {name: found for name, found in settings.items() if found} == {
        "api": {"RAW_RESPONSES_S3_BUCKET"},
        "dagster-webserver": {
            "RAW_RESPONSES_S3_BUCKET",
            "DATA_AWS_ACCESS_KEY_ID",
            "DATA_AWS_SECRET_ACCESS_KEY",
        },
    }


def test_only_dagster_can_send_success_signals_and_not_unless_told() -> None:
    """The imports and the backup run there; any other stack leaves the switch off."""
    switches = {
        name: service["environment"]["SUCCESS_SIGNALS_ENABLED"]
        for name, service in _services().items()
        if "SUCCESS_SIGNALS_ENABLED" in service.get("environment", {})
    }

    assert switches == {"dagster-webserver": "${SUCCESS_SIGNALS_ENABLED:-false}"}
