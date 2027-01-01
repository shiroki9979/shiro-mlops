"""List the open tech-debt issues whose text names a file the change touches.

A tech-debt issue is due when its trigger fires (docs/agents/tech-debt.md). This prints, for each
open issue that names a file in `git diff base...head`, its number, title, the files it names and
its `## Trigger` section. Whether a trigger has fired is for the reader to judge: an issue can
name a file the change touches for another reason, and a trigger can fire without any file named.

An issue names a file by its path from the repository root, or, for a file under src/, by the
last two parts of that path (`ml_tasks/monitoring.py`). A renamed file counts under both names.

Every call goes through `gh api`, so it needs `gh` and a token.
Exit code: 0 when the lookup worked, whether or not an issue matches; 1 when git or gh fails;
2 for invalid arguments.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from tracker_links import PAGE_SIZE, Api, _origin_repo, _pages, gh_api

LABEL = "tech-debt"
_TRIGGER_SECTION = re.compile(r"^## Trigger[ \t]*\n(.*?)(?=^#{1,2} |\Z)", re.I | re.M | re.S)
_BEFORE_A_PATH = r"(?:(?<![\w./-])|/(?:blob|tree)/[^/\s]+/)"
_AFTER_A_PATH = r"(?![\w/-]|\.\w)"


def named_files(text: str, changed: Sequence[str]) -> list[str]:
    """Return the changed files that `text` names."""
    return [path for path in changed if _names(text, path)]


def trigger(body: str) -> str:
    """Return the text of an issue's Trigger section, or a note that it has none."""
    section = _TRIGGER_SECTION.search(body)
    return (section and section.group(1).strip()) or "(no ## Trigger section)"


def main(argv: Sequence[str] | None = None, api: Api = gh_api) -> int:
    args = _parser().parse_args(argv)
    changed = _changed_files(args.base, args.head)
    issues = _open_issues(api)
    matches = [(issue, files) for issue in issues if (files := named_files(issue["body"], changed))]
    for issue, files in matches:
        print(f"#{issue['number']} {issue['title']}")
        print(f"  Files: {', '.join(files)}")
        print("  Trigger:")
        print("\n".join(f"    {line}".rstrip() for line in trigger(issue["body"]).splitlines()))
        print()
    print(
        f"{len(matches)} of {len(issues)} open {LABEL} issues name a file among the "
        f"{len(changed)} changed in {args.base}...{args.head}"
    )
    return 0


def _names(text: str, path: str) -> bool:
    names = [path]
    if path.startswith("src/"):
        names.append("/".join(path.split("/")[-2:]))
    alternatives = "|".join(re.escape(name) for name in names)
    pattern = rf"{_BEFORE_A_PATH}(?:{alternatives}){_AFTER_A_PATH}"
    # WHY-NOT(ASCII): by default \w takes in Chinese characters, so a path written directly
    # against Chinese text would not match.
    return re.search(pattern, text, re.ASCII) is not None


def _changed_files(base: str, head: str) -> list[str]:
    command = ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        raise SystemExit(f"cannot run git: {error}") from error
    if result.returncode != 0:
        raise SystemExit(f"{' '.join(command)} failed: {result.stderr.strip()}")
    return [path for path in result.stdout.split("\0") if path]


def _open_issues(api: Api) -> list[dict[str, Any]]:
    """Read the open tech-debt issues, with bodies in Unix line endings and never None."""
    try:
        repo = os.environ.get("GITHUB_REPOSITORY") or _origin_repo()
        path = f"repos/{repo}/issues?labels={LABEL}&state=open&per_page={PAGE_SIZE}"
        items = list(_pages(api, path))
    except (OSError, ValueError) as error:
        raise SystemExit(f"cannot read the {LABEL} issues through gh: {error}") from error
    return [
        {**item, "body": (item["body"] or "").replace("\r\n", "\n")}
        for item in items
        if "pull_request" not in item
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base", default="origin/dev", help="default: %(default)s")
    parser.add_argument("--head", default="HEAD", help="default: %(default)s")
    return parser


if __name__ == "__main__":
    sys.exit(main())
