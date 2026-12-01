"""The image's production dependencies, recorded at build and checked against the worktree at startup.

The API and Dagster images install only the root project's production dependencies; the code
they run is the mounted worktree. The build records the SHA-256 of
``uv export --frozen --no-dev --no-emit-workspace --package shiro-mlops`` and startup recomputes
it from the worktree, so a worktree locked to other packages stops the process instead of running
on packages it was never tested with. Dev extras and ``lab/`` dependencies are not exported, so
changing them never stops startup.
"""

from __future__ import annotations

# WHY-NOT(argparse): the image build runs this file by path, with no shiro_mlops on the path and
# no worktree mounted, so importing anything beyond the standard library breaks the build.
import argparse
import hashlib
import subprocess
from pathlib import Path

# WHY-NOT(EXPORT_COMMAND): --no-cache because uv has no cache to write in a container; --no-header
# because the header echoes the command line, so the build's -o path would change the hash.
EXPORT_COMMAND = (
    "uv",
    "--no-cache",
    "export",
    "--frozen",
    "--no-dev",
    "--no-emit-workspace",
    "--package",
    "shiro-mlops",
    "--no-header",
)


class ImageDependenciesMismatchError(RuntimeError):
    """The worktree locks other production dependencies than the image installed."""


def production_dependencies_sha256(repo_root: Path) -> str:
    """SHA-256 of the production dependencies ``repo_root``'s lock pins, as the image installs them."""
    exported = subprocess.run(
        EXPORT_COMMAND, cwd=repo_root, check=True, capture_output=True, text=True
    ).stdout
    return hashlib.sha256(exported.encode("utf-8")).hexdigest()


def record_image_dependencies(repo_root: Path, output: Path) -> None:
    """Write the hash the image build installed from; startup compares the worktree against it."""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(production_dependencies_sha256(repo_root) + "\n", encoding="utf-8")


def verify_image_dependencies(repo_root: Path, recorded: Path | None) -> None:
    """Raise unless the worktree locks the production dependencies the image installed.

    ``recorded`` is ``None`` outside an image: local runs install from the worktree itself.
    """
    if recorded is None:
        return
    expected = recorded.read_text(encoding="utf-8").strip()
    actual = production_dependencies_sha256(repo_root)
    if actual != expected:
        raise ImageDependenciesMismatchError(
            f"Production dependencies in {repo_root.resolve()}/uv.lock (sha256 {actual}) differ "
            f"from the ones this image installed (sha256 {expected}). Rebuild the image: "
            "make compose-up"
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["record"])
    parser.add_argument("output", type=Path, help="file the image build writes the hash to")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    record_image_dependencies(args.repo_root, args.output)


if __name__ == "__main__":
    main()
