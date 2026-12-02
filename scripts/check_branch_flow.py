"""Decide whether a PR follows the branch flow (docs/agents/issue-tracker.md#branches).

PRs into `dev` always pass. A PR into `main` passes when its head is `dev` (a release), or as a
stop-loss shortcut (ADR-0020 §2.8) when every change sits under `serving/`, or deletes a task
config `tasks/<task_id>.toml`. Adding or modifying a task config is not a stop-loss.

The changes come from `git diff --name-status -z --no-renames` in a file, read as data only.
Exit code: 0 when the PR passes, 1 when it is blocked, 2 for invalid arguments.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

RELEASE_HEAD = "dev"
RELEASE_BASE = "main"
DOCS_ANCHOR = "docs/agents/issue-tracker.md#branches"
# SYNC(src/shiro_mlops/core/config.py): the workflow runs this script without the project, so the
# desired-state and task-config folders are repeated from Settings.serving_dir and the tasks dir.
DESIRED_STATE_DIR = "serving"
TASK_CONFIG_DIR = "tasks"


def branch_flow_problem(base_ref: str, head_ref: str, name_status: str) -> str | None:
    """Return why the PR is blocked, or None when it follows the branch flow."""
    if base_ref != RELEASE_BASE or head_ref == RELEASE_HEAD:
        return None
    changes = parse_name_status(name_status)
    if not changes:
        return f"PR '{head_ref}' into main changes nothing; only dev releases go into main"
    outside = [path for status, path in changes if not is_stop_loss_change(status, path)]
    if not outside:
        return None
    return (
        f"Pull requests into main must come from dev, unless every change is under serving/ or "
        f"deletes a tasks/<task_id>.toml (stop-loss, ADR-0020 §2.8). Head '{head_ref}' also "
        f"changes: {', '.join(outside)}. Retarget this PR to dev (gh pr edit <number> --base dev), "
        f"or split the stop-loss part out; see {DOCS_ANCHOR}."
    )


def parse_name_status(name_status: str) -> list[tuple[str, str]]:
    fields = [field for field in name_status.split("\0") if field]
    if len(fields) % 2:
        raise ValueError(
            "name-status output must pair each status with one path (use --no-renames)"
        )
    return list(zip(fields[::2], fields[1::2], strict=True))


def is_stop_loss_change(status: str, path: str) -> bool:
    parts = PurePosixPath(path).parts
    if parts[0] == DESIRED_STATE_DIR and len(parts) > 1:
        return True
    is_task_config = len(parts) == 2 and parts[0] == TASK_CONFIG_DIR and parts[1].endswith(".toml")
    return status == "D" and is_task_config


# WHY-NOT(escape_command_data): printing PR branch names and paths raw would let a newline in
# them start a new workflow command in the public log (ADR-0016).
def escape_command_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--head-ref", required=True)
    parser.add_argument("--changes", required=True, type=Path)
    args = parser.parse_args(argv)
    problem = branch_flow_problem(
        args.base_ref, args.head_ref, args.changes.read_text(encoding="utf-8")
    )
    if problem is not None:
        print(f"::error title=Wrong PR base branch::{escape_command_data(problem)}")
        return 1
    print(escape_command_data(f"PR {args.head_ref} -> {args.base_ref} follows the branch flow"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
