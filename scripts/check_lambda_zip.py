"""Check the entries of a data-layer Lambda's zip, as `terraform test` built it from src/.

The zip must hold exactly src/shiro_mlops/__init__.py and the *.py and *.json files directly in the
Lambda's own package under src/shiro_mlops/, each a regular file of mode 0644 with the same bytes as
in src/: no bytecode, tests, other subpackages or directory entries. `raw_responses`, the fetcher,
has both kinds (docs/reference/cloud-fetch.md §3); `discord`, the notification forwarder, has no
JSON, so its zip ships only *.py (§8 there). The data layer's Terraform test checks the file set it
hands the archive provider; this checks what the provider wrote. Standard library only, so
`make infra-check` runs it with python3.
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
PACKAGE_SUFFIXES = frozenset({".py", ".json"})
ENTRY_MODE = stat.S_IFREG | 0o644
UNIX = 3


def expected_files(src: Path, package: str) -> dict[str, Path]:
    """Each entry name the zip must hold, with the file under ``src`` it must equal."""
    names = ["shiro_mlops/__init__.py"] + [
        f"shiro_mlops/{package}/{path.name}"
        for path in (src / "shiro_mlops" / package).iterdir()
        if path.is_file() and path.suffix in PACKAGE_SUFFIXES
    ]
    return {name: src / name for name in sorted(names)}


def problems(archive: zipfile.ZipFile, src: Path, package: str) -> list[str]:
    expected = expected_files(src, package)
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
    parser.add_argument(
        "--package", required=True, help="the Lambda's package under src/shiro_mlops/"
    )
    parser.add_argument("--src", type=Path, default=REPO_ROOT / "src", help="the src/ directory")
    args = parser.parse_args(argv)
    try:
        with zipfile.ZipFile(args.zip_path) as archive:
            found = problems(archive, args.src, args.package)
    except (OSError, zipfile.BadZipFile) as error:
        print(f"lambda zip check: cannot read {args.zip_path}: {error}", file=sys.stderr)
        return 2
    for problem in found:
        print(f"lambda zip check: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
