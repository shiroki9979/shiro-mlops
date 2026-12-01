"""Host update command: move the host's deployment checkout to a release commit.

Run by hand on the host, from the main checkout that holds ``data/`` (ADR-0020 §2.8)::

    uv run python -m shiro_mlops.deployment.host_update [--to REV] [--force]

It fetches the release branch and compares the checkout's commit with the target, by
default the release branch's newest commit:

- every changed path is under ``serving/``: fast-forward, no service is stopped;
- anything else: wait for running Dagster runs to finish and for a gap between two
  Taipower snapshot captures, stop the API and Dagster, move the worktree, rebuild and
  start, then run the container smoke check. A failed smoke check is reported with the
  previous commit; nothing is moved back automatically.

``--to`` names an earlier ancestor of the release branch to move back to, unless the
move would drop a schema migration. Every run in the main checkout appends one
``worktree_update`` record, the authority on which commit the host runs; a run in a
linked worktree is refused before anything is touched or recorded.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from shiro_mlops.core.datetime_utils import TAIWAN_TZ
from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)
from shiro_mlops.deployment.git_checkout import GitCheckout, GitError

CLI_DESCRIPTION = (
    "Move the host's deployment checkout to the release branch, or back to an earlier "
    "release with --to, and record the run in worktree_update."
)

RELEASE_REMOTE = "origin"
RELEASE_BRANCH = "main"
SERVING_DIR = "serving/"
SCHEMA_MIGRATIONS_PATH = "src/shiro_mlops/core/schema_migrations.py"
_MIGRATION_ID = re.compile(r"SchemaMigration\(\s*\"(\d{4}_\w+)\"")

# SYNC(src/shiro_mlops/pipelines/schedules.py, src/shiro_mlops/pipelines/smoke_check.py): 台電快照擷取的 cron 為每 10 分鐘
SNAPSHOT_CAPTURE_INTERVAL = timedelta(minutes=10)
# WHY-NOT(CAPTURE_GRACE): 擷取整點剛過時排程的 run 可能還沒出現在 Dagster，直接停機會中斷它；先等它登記，再一併等它結束。
CAPTURE_GRACE = timedelta(minutes=1)

# SYNC(docker/docker-compose.yml): dagster-webserver 發布在主機的 127.0.0.1:3000
DAGSTER_GRAPHQL_URL = "http://127.0.0.1:3000/graphql"
COMPOSE_FILE = "docker/docker-compose.yml"
STOPPED_SERVICES = ("api", "dagster-webserver")
_IN_PROGRESS_RUNS_QUERY = """
query InProgressRuns {
  runsOrError(filter: {statuses: [QUEUED, NOT_STARTED, STARTING, STARTED, CANCELING]}) {
    __typename
    ... on Runs { results { runId } }
    ... on PythonError { message }
  }
}
"""


class LinkedWorktreeError(RuntimeError):
    """The command was run in a linked worktree, which is never the host's deployment."""


class ServiceError(RuntimeError):
    """Docker Compose or Dagster did not do what the command asked."""


class HostServices(Protocol):
    """The running stack the full update stops, rebuilds and checks."""

    def in_progress_runs(self) -> int: ...

    def stop(self) -> None: ...

    def rebuild_and_start(self) -> None: ...

    def smoke_check(self) -> bool: ...


@dataclass(frozen=True)
class UpdateOptions:
    """``to`` is a revision to move to instead of the release branch's newest commit."""

    to: str | None = None
    force: bool = False
    run_wait_timeout: timedelta = timedelta(minutes=30)
    downtime_budget: timedelta = timedelta(minutes=5)
    poll_interval: timedelta = timedelta(seconds=15)


@dataclass
class _Run:
    """What one run decided so far; becomes the record when it ends."""

    start: str
    target: str | None = None
    method: UpdateMethod | None = None


class _RunEndedError(Exception):
    """Ends a run early with the outcome and reason its record carries."""

    def __init__(self, outcome: UpdateOutcome, detail: str) -> None:
        super().__init__(detail)
        self.outcome = outcome
        self.detail = detail


def taiwan_clock() -> datetime:
    return datetime.now(ZoneInfo(TAIWAN_TZ)).replace(tzinfo=None)


def update_host(
    checkout: GitCheckout,
    services: HostServices,
    store: WorktreeUpdateStore,
    options: UpdateOptions,
    *,
    now: Callable[[], datetime] = taiwan_clock,
    sleep: Callable[[float], None] = time.sleep,
) -> WorktreeUpdate:
    """Run the update once and append its record; idempotent at the release's tip.

    Raises
    ------
    LinkedWorktreeError
        When ``checkout`` is a linked worktree; nothing is moved or recorded.
    """
    if checkout.is_linked_worktree():
        raise LinkedWorktreeError(
            f"{checkout.directory} is a linked worktree; the host update runs only in the "
            "main checkout that holds data/."
        )
    run = _Run(start=checkout.head())
    try:
        _update(checkout, services, options, run, now, sleep)
        outcome, detail = UpdateOutcome.SUCCEEDED, ""
        if run.target == run.start:
            outcome = UpdateOutcome.UP_TO_DATE
    except _RunEndedError as ended:
        outcome, detail = ended.outcome, ended.detail
    except GitError as error:
        outcome, detail = UpdateOutcome.ABORTED, str(error)
    record = WorktreeUpdate(
        from_commit=run.start,
        to_commit=checkout.head(),
        target_commit=run.target,
        method=run.method,
        outcome=outcome,
        forced=options.force,
        detail=detail,
        updated_at=now(),
    )
    store.append(record)
    return record


def _update(
    checkout: GitCheckout,
    services: HostServices,
    options: UpdateOptions,
    run: _Run,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> None:
    _require_clean_release_checkout(checkout)
    run.target = _resolve_target(checkout, run.start, options.to)
    if run.target == run.start:
        return
    move = _choose_move(checkout, run.start, run.target)
    changed = checkout.changed_paths(run.start, run.target)
    if all(path.startswith(SERVING_DIR) for path in changed):
        run.method = UpdateMethod.SERVING_ONLY
        move(run.target)
        return
    run.method = UpdateMethod.FULL
    if not options.force:
        _wait_for_quiet_window(services, options, now, sleep)
    _restart_around(services, move, run.target, run.start)


def _abort(detail: str) -> _RunEndedError:
    return _RunEndedError(UpdateOutcome.ABORTED, detail)


def _require_clean_release_checkout(checkout: GitCheckout) -> None:
    branch = checkout.branch()
    if branch != RELEASE_BRANCH:
        raise _abort(f"the checkout is on {branch or 'a detached HEAD'}, not {RELEASE_BRANCH}")
    changes = checkout.uncommitted_changes()
    if changes:
        raise _abort(f"the checkout has uncommitted changes: {'; '.join(changes)}")


def _resolve_target(checkout: GitCheckout, start: str, to: str | None) -> str:
    release = f"{RELEASE_REMOTE}/{RELEASE_BRANCH}"
    checkout.fetch(RELEASE_REMOTE, RELEASE_BRANCH)
    if not checkout.is_ancestor(start, release):
        raise _abort(f"{start} is not on {release}; commits made on the host are never discarded")
    target = checkout.resolve(to or release)
    if target is None:
        raise _abort(f"{to} names no commit")
    if not checkout.is_ancestor(target, release):
        raise _abort(f"{to} ({target}) is not on {release}")
    return target


def _choose_move(checkout: GitCheckout, start: str, target: str) -> Callable[[str], None]:
    if checkout.is_ancestor(start, target):
        return checkout.fast_forward
    dropped = _migration_ids(checkout, start) - _migration_ids(checkout, target)
    if dropped:
        raise _abort(
            f"moving back to {target} would drop schema migrations {', '.join(sorted(dropped))}; "
            "a release with a schema migration can only be fixed forward"
        )
    return checkout.move_back


def _migration_ids(checkout: GitCheckout, revision: str) -> set[str]:
    source = checkout.file_at(revision, SCHEMA_MIGRATIONS_PATH) or ""
    return set(_MIGRATION_ID.findall(source))


def _wait_for_quiet_window(
    services: HostServices,
    options: UpdateOptions,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> None:
    """Wait until no run is in progress and the downtime fits before the next capture."""
    if options.downtime_budget > SNAPSHOT_CAPTURE_INTERVAL - CAPTURE_GRACE:
        raise _abort(
            f"a downtime of {options.downtime_budget} cannot fit between two Taipower "
            "snapshot captures"
        )
    deadline = now() + options.run_wait_timeout
    while True:
        moment = now()
        resume = _safe_to_stop_from(moment, options.downtime_budget)
        if resume == moment and not _runs_in_progress(services):
            return
        if resume == moment:
            resume = moment + options.poll_interval
        if moment >= deadline:
            raise _abort(
                f"waited {options.run_wait_timeout} without a moment free of Dagster runs "
                "and Taipower snapshot captures; the worktree was not moved"
            )
        sleep((min(resume, deadline) - moment).total_seconds())


def _safe_to_stop_from(moment: datetime, downtime: timedelta) -> datetime:
    """The earliest instant from ``moment`` whose downtime spans no snapshot capture."""
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    last_capture = midnight + (moment - midnight) // SNAPSHOT_CAPTURE_INTERVAL * (
        SNAPSHOT_CAPTURE_INTERVAL
    )
    if moment < last_capture + CAPTURE_GRACE:
        return last_capture + CAPTURE_GRACE
    if moment + downtime > last_capture + SNAPSHOT_CAPTURE_INTERVAL:
        return last_capture + SNAPSHOT_CAPTURE_INTERVAL + CAPTURE_GRACE
    return moment


def _runs_in_progress(services: HostServices) -> bool:
    try:
        return services.in_progress_runs() > 0
    except ServiceError as error:
        raise _abort(f"cannot list Dagster runs: {error}") from error


def _restart_around(
    services: HostServices, move: Callable[[str], None], target: str, start: str
) -> None:
    """Stop, move, rebuild and start, then smoke check; a failure never moves back."""
    try:
        services.stop()
    except ServiceError as error:
        raise _abort(f"cannot stop the API and Dagster: {error}") from error
    try:
        move(target)
    except GitError as error:
        raise _abort(f"cannot move the worktree: {error}; {_start_again(services)}") from error
    move_back = f"to move back, run the update with --to {start}"
    try:
        services.rebuild_and_start()
    except ServiceError as error:
        raise _RunEndedError(
            UpdateOutcome.FAILED, f"rebuild or start failed: {error}; {move_back}"
        ) from error
    if not services.smoke_check():
        raise _RunEndedError(UpdateOutcome.FAILED, f"smoke check failed; {move_back}")


def _start_again(services: HostServices) -> str:
    """Bring the stopped services back on the unmoved worktree; say whether that worked."""
    try:
        services.rebuild_and_start()
    except ServiceError as error:
        return f"the services are still stopped: {error}"
    return "the services were started again on the unmoved worktree"


@dataclass
class ComposeServices:
    """The local stack of ``docker/docker-compose.yml``, run from the main checkout."""

    repo_root: Path
    graphql_url: str = DAGSTER_GRAPHQL_URL
    env_file: str = ".env"
    stopped: Sequence[str] = field(default=STOPPED_SERVICES)

    def _compose(self, *args: str) -> None:
        command = ["docker", "compose", "--env-file", self.env_file, "-f", COMPOSE_FILE, *args]
        if subprocess.run(command, cwd=self.repo_root, check=False).returncode != 0:
            raise ServiceError(f"{' '.join(command)} failed")

    def in_progress_runs(self) -> int:
        request = urllib.request.Request(
            self.graphql_url,
            data=json.dumps({"query": _IN_PROGRESS_RUNS_QUERY}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = json.load(response)
        except OSError as error:
            raise ServiceError(f"{self.graphql_url}: {error}") from error
        runs = (payload.get("data") or {}).get("runsOrError") or {}
        if runs.get("__typename") != "Runs":
            raise ServiceError(f"{self.graphql_url}: {runs.get('message') or payload}")
        return len(runs["results"])

    def stop(self) -> None:
        self._compose("stop", *self.stopped)

    def rebuild_and_start(self) -> None:
        self._compose("up", "-d", "--build")

    def smoke_check(self) -> bool:
        try:
            self._compose(
                "exec",
                "-T",
                "dagster-webserver",
                "python",
                "-m",
                "shiro_mlops.pipelines.smoke_check",
            )
        except ServiceError:
            return False
        return True


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument(
        "--to",
        help=f"an earlier commit of {RELEASE_REMOTE}/{RELEASE_BRANCH} to move back to",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="do not wait for Dagster runs or for a gap between Taipower snapshot captures",
    )
    parser.add_argument(
        "--run-wait-timeout",
        type=float,
        default=UpdateOptions.run_wait_timeout.total_seconds(),
        help="seconds to wait for runs to finish and for a capture gap before aborting",
    )
    parser.add_argument(
        "--downtime-budget",
        type=float,
        default=UpdateOptions.downtime_budget.total_seconds(),
        help="seconds the stop, rebuild and start may take; must end before the next capture",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 when the host runs the target, 1 when the run aborted or failed, 2 when refused."""
    args = _parse_args(argv)
    checkout = GitCheckout(Path.cwd())
    if checkout.is_linked_worktree():
        print(
            f"Refused: {Path.cwd()} is a linked worktree. Run the host update in the main "
            "checkout.",
            file=sys.stderr,
        )
        return 2
    engine = get_timescale_engine()
    # WHY-NOT(ensure_timescale_hypertables): 在移動工作樹之前套用 schema；移動之後重啟的新版程式可能
    # 記下這個 process 不認得的遷移，此時再呼叫會拋 UnknownSchemaMigrationError，紀錄就寫不進去。
    ensure_timescale_hypertables(engine)
    root = checkout.main_checkout().directory
    options = UpdateOptions(
        to=args.to,
        force=args.force,
        run_wait_timeout=timedelta(seconds=args.run_wait_timeout),
        downtime_budget=timedelta(seconds=args.downtime_budget),
    )
    record = update_host(
        checkout, ComposeServices(repo_root=root), WorktreeUpdateStore(engine), options
    )
    print(
        f"{record.outcome.value}: {record.from_commit} -> {record.to_commit} "
        f"({record.method.value if record.method else 'no move'})"
    )
    if record.detail:
        print(record.detail)
    return 0 if record.outcome in (UpdateOutcome.SUCCEEDED, UpdateOutcome.UP_TO_DATE) else 1


if __name__ == "__main__":
    sys.exit(main())
