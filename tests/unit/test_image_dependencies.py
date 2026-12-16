"""The image records its production dependencies; the API and Dagster refuse a worktree that differs.

These run the real ``uv export --frozen`` against copies of the repo's lock, which reads only local
files, so they stay offline.
"""

import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shiro_mlops.core.config import settings
from shiro_mlops.core.image_dependencies import (
    ImageDependenciesMismatchError,
    record_image_dependencies,
    verify_image_dependencies,
)
from shiro_mlops.service.api import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
# 只在 [project.optional-dependencies] dev 與 lab/ 成員裡的套件，以及根專案的正式相依。
DEV_ONLY = "ruff"
LAB_ONLY = "optuna"
PRODUCTION = "holidays"


@pytest.fixture
def worktree(tmp_path: Path) -> Path:
    """A worktree holding the files ``uv export`` reads, as the image build copies them."""
    root = tmp_path / "worktree"
    root.mkdir()
    for name in ("pyproject.toml", "uv.lock", "README.md"):
        shutil.copy(REPO_ROOT / name, root / name)
    return root


def _change_locked_artifact(root: Path, package: str) -> None:
    """Swap one artifact hash of ``package``, as a re-release or a lock update would."""
    lock = root / "uv.lock"
    text = lock.read_text(encoding="utf-8")
    start = text.index(f'[[package]]\nname = "{package}"\n')
    end = text.index("[[package]]", start + 1)
    block = re.sub(r"sha256:[0-9a-f]{64}", "sha256:" + "0" * 64, text[start:end], count=1)
    assert block != text[start:end], f"{package} has no artifact hash"
    lock.write_text(text[:start] + block + text[end:], encoding="utf-8")


def _recorded(root: Path, tmp_path: Path) -> Path:
    recorded = tmp_path / "dependencies.sha256"
    record_image_dependencies(root, recorded)
    return recorded


def test_an_unchanged_worktree_matches_the_image(worktree: Path, tmp_path: Path) -> None:
    recorded = _recorded(worktree, tmp_path)

    verify_image_dependencies(worktree, recorded)


def test_a_changed_production_dependency_stops_startup(worktree: Path, tmp_path: Path) -> None:
    recorded = _recorded(worktree, tmp_path)
    _change_locked_artifact(worktree, PRODUCTION)

    with pytest.raises(ImageDependenciesMismatchError, match="[Rr]ebuild"):
        verify_image_dependencies(worktree, recorded)


@pytest.mark.parametrize("package", [DEV_ONLY, LAB_ONLY])
def test_dev_and_lab_dependencies_do_not_stop_startup(
    worktree: Path, tmp_path: Path, package: str
) -> None:
    """The image installs neither, so changing them leaves what it runs unchanged."""
    recorded = _recorded(worktree, tmp_path)
    _change_locked_artifact(worktree, package)

    verify_image_dependencies(worktree, recorded)


def test_outside_an_image_there_is_nothing_to_compare(worktree: Path) -> None:
    """Local runs and tests install from the worktree itself, so no record exists."""
    verify_image_dependencies(worktree, None)


def test_the_api_refuses_to_start_on_a_worktree_the_image_does_not_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = tmp_path / "dependencies.sha256"
    recorded.write_text("0" * 64 + "\n", encoding="utf-8")
    monkeypatch.setattr(settings, "IMAGE_DEPENDENCIES_SHA256_FILE", recorded)

    with pytest.raises(ImageDependenciesMismatchError), TestClient(create_app()):
        pass
