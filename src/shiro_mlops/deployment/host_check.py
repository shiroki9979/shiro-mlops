"""Host-side smoke checks of the deployment checkout; they report and never fix.

Run on the host by ``make smoke-check`` before the container smoke check, since the
containers have no git::

    uv run python -m shiro_mlops.deployment.host_check

They inspect the repository's main checkout wherever they are run from. FAIL: the main
checkout is not on the release branch, has uncommitted changes, or its HEAD is not the
commit of the newest ``worktree_update`` record. WARNING: it is behind the release
branch as of the last fetch. Exit status is 1 when any check fails.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from shiro_mlops.core.database import get_timescale_engine
from shiro_mlops.data.worktree_update_store import WorktreeUpdateStore
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.deployment.host_update import RELEASE_BRANCH, RELEASE_REMOTE

CLI_DESCRIPTION = (
    "Host-side smoke checks: the main checkout is on the release branch, clean, and at "
    "the commit of the newest worktree_update record."
)


class HostCheckStatus(StrEnum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"


@dataclass(frozen=True)
class HostCheckResult:
    name: str
    status: HostCheckStatus
    detail: str


def run_host_checks(checkout: GitCheckout, store: WorktreeUpdateStore) -> list[HostCheckResult]:
    """Check the main checkout of ``checkout``'s repository against the update log."""
    main = checkout.main_checkout()
    head = main.head()
    return [
        _check_branch(main),
        _check_clean(main),
        _check_recorded_commit(head, store.latest_commit()),
        _check_behind_release(main, head),
    ]


def _check_branch(main: GitCheckout) -> HostCheckResult:
    branch = main.branch()
    if branch == RELEASE_BRANCH:
        return HostCheckResult("release branch", HostCheckStatus.PASS, f"on {branch}")
    return HostCheckResult(
        "release branch",
        HostCheckStatus.FAIL,
        f"{main.directory} is on {branch or 'a detached HEAD'}, not {RELEASE_BRANCH}",
    )


def _check_clean(main: GitCheckout) -> HostCheckResult:
    changes = main.uncommitted_changes()
    if not changes:
        return HostCheckResult("uncommitted changes", HostCheckStatus.PASS, "none")
    return HostCheckResult("uncommitted changes", HostCheckStatus.FAIL, "; ".join(changes))


def _check_recorded_commit(head: str, recorded: str | None) -> HostCheckResult:
    if recorded == head:
        return HostCheckResult("recorded commit", HostCheckStatus.PASS, f"HEAD {head}")
    if recorded is None:
        detail = f"HEAD {head}, but worktree_update has no record; run the host update"
    else:
        detail = (
            f"HEAD {head} differs from the recorded {recorded}; it moved without the host update"
        )
    return HostCheckResult("recorded commit", HostCheckStatus.FAIL, detail)


def _check_behind_release(main: GitCheckout, head: str) -> HostCheckResult:
    release = f"{RELEASE_REMOTE}/{RELEASE_BRANCH}"
    if main.resolve(release) is None:
        return HostCheckResult("behind release", HostCheckStatus.WARNING, f"no {release} ref")
    behind = main.commits_between(head, release)
    if behind == 0:
        return HostCheckResult("behind release", HostCheckStatus.PASS, f"at or ahead of {release}")
    return HostCheckResult(
        "behind release",
        HostCheckStatus.WARNING,
        f"{behind} commit(s) behind {release} as of the last fetch",
    )


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description=CLI_DESCRIPTION).parse_args(argv)
    results = run_host_checks(GitCheckout(Path.cwd()), WorktreeUpdateStore(get_timescale_engine()))
    for result in results:
        print(f"[{result.status}] host {result.name}: {result.detail}")
    return 1 if any(result.status == HostCheckStatus.FAIL for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
