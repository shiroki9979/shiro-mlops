"""Check the entries of the cloud fetcher's zip, as `terraform test` built it from src/.

The zip must hold exactly src/shiro_mlops/__init__.py and the *.py and *.json files directly in
src/shiro_mlops/raw_responses/, each a regular file of mode 0644 with the same bytes as in src/:
no bytecode, tests, other subpackages or directory entries (docs/reference/cloud-fetch.md §3).
The data layer's Terraform test checks the file set it hands the archive provider; this checks
what the provider wrote. Standard library only, so `make infra-check` runs it with python3.
Exit code: 0 when the zip passes, 1 when it does not, 2 when it cannot be read.
"""

from __future__ import annotations

import argparse
import stat
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FETCHER_PACKAGE = "shiro_mlops/raw_responses"
FETCHER_SUFFIXES = frozenset({".py", ".json"})
ENTRY_MODE = stat.S_IFREG | 0o644
UNIX = 3


def expected_files(src: Path) -> dict[str, Path]:
    """Each entry name the zip must hold, with the file under ``src`` it must equal."""
    package = src / FETCHER_PACKAGE
    names = ["shiro_mlops/__init__.py"] + [
        f"{FETCHER_PACKAGE}/{path.name}"
        for path in package.iterdir()
        if path.is_file() and path.suffix in FETCHER_SUFFIXES
    ]
    return {name: src / name for name in sorted(names)}


def problems(archive: zipfile.ZipFile, src: Path) -> list[str]:
    expected = expected_files(src)
    entries = {info.filename: info for info in archive.infolist()}
    found = [f"unexpected entry {name}" for name in sorted(set(entries) - set(expected))]
    found += [f"missing entry {name}" for name in sorted(set(expected) - set(entries))]
    for name in sorted(set(entries) & set(expected)):
        info = entries[name]
        mode = info.external_attr >> 16 if info.create_system == UNIX else 0
        if mode != ENTRY_MODE:
            found.append(f"{name} has mode {mode:o}, expected {ENTRY_MODE:o}")
        if archive.read(info) != expected[name].read_bytes():
            found.append(f"{name} differs from src/{name}")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "zip_path", type=Path, help="the zip, e.g. infra/terraform/data/build/fetch.zip"
    )
    parser.add_argument("--src", type=Path, default=REPO_ROOT / "src", help="the src/ directory")
    args = parser.parse_args(argv)
    try:
        with zipfile.ZipFile(args.zip_path) as archive:
            found = problems(archive, args.src)
    except (OSError, zipfile.BadZipFile) as error:
        print(f"fetch zip check: cannot read {args.zip_path}: {error}", file=sys.stderr)
        return 2
    for problem in found:
        print(f"fetch zip check: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
