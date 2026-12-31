"""Decide whether a pull request changes only Markdown, so lint-and-test can skip pytest.

No test reads a Markdown file, except the root README.md: pyproject.toml packages it, so
changing it rebuilds the project. A pull request whose every changed path is another `.md` file
therefore cannot change what pytest reports, and lint-and-test skips its two pytest steps on it
(docs/reference/github-rulesets.md §2.1). Lint still runs: ruff formats the Python blocks in
Markdown. Anything else, or no change at all, keeps the tests.

The changes come from `git diff --name-status -z --no-renames` in a file, read as data only:
without rename detection a file renamed to `.md` still shows its old path as deleted.
Prints `docs_only=true` or `docs_only=false`, the line a workflow step appends to GITHUB_OUTPUT.
Exit code: 0 once the decision is printed, 2 for invalid arguments.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

DOC_SUFFIX = ".md"
PACKAGED_README = "README.md"


def changes_only_docs(name_status: str) -> bool:
    """Say whether the listing names at least one path and every one is unpackaged Markdown."""
    fields = [field for field in name_status.split("\0") if field]
    if len(fields) % 2:
        raise ValueError(
            "name-status output must pair each status with one path (use --no-renames)"
        )
    paths = fields[1::2]
    return bool(paths) and all(
        path.endswith(DOC_SUFFIX) and path != PACKAGED_README for path in paths
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--changes", required=True, type=Path)
    args = parser.parse_args(argv)
    decision = changes_only_docs(args.changes.read_text(encoding="utf-8"))
    print(f"docs_only={str(decision).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
