"""The host update command against throwaway git repositories built in tmp_path (ADR-0020 §2.8)."""

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdateStore,
)
from shiro_mlops.deployment import host_update
from shiro_mlops.deployment.git_checkout import GitCheckout
from shiro_mlops.deployment.host_update import (
    LinkedWorktreeError,
    UpdateOptions,
    main,
    update_host,
)

# 擷取整點 10:00、10:10 之間，離下一次擷取還有 9 分鐘。
QUIET_MOMENT = datetime(2026, 12, 1, 10, 1)


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+08:00"}
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    )
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {sorted(files)}")
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Repos:
    """A release remote, a maintainer's clone that pushes to it, and the host's checkout."""

    upstream: Path
    author: Path
    host: Path

    def release(self, files: dict[str, str]) -> str:
        """Commit on the maintainer's clone and push it to the remote's release branch."""
        commit = _commit(self.author, files)
        _git(self.author, "push", "-q", "origin", "main")
        return commit

    def host_head(self) -> str:
        return _git(self.host, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    upstream = tmp_path / "upstream.git"
    author = tmp_path / "author"
    host = tmp_path / "host"
    _git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(upstream))
    _git(tmp_path, "init", "-q", "--initial-branch=main", str(author))
    for repo in (author,):
        _git(repo, "config", "user.name", "Maintainer")
        _git(repo, "config", "user.email", "maintainer@example.com")
        _git(repo, "config", "commit.gpgsign", "false")
    _git(author, "remote", "add", "origin", str(upstream))
    _commit(author, {"src/app.py": "VERSION = 1\n", "serving/task.toml": "auto_train = true\n"})
    _git(author, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", "--branch", "main", str(upstream), str(host))
    return Repos(upstream=upstream, author=author, host=host)


@dataclass
class FakeClock:
    """Taiwan-local time that only moves when the command sleeps."""

    now_value: datetime = QUIET_MOMENT

    def now(self) -> datetime:
        return self.now_value

    def sleep(self, seconds: float) -> None:
        self.now_value += timedelta(seconds=seconds)


@dataclass
class FakeServices:
    """Stands in for Docker Compose and Dagster; records what the command asked of it."""

    clock: FakeClock
    runs_finish_at: datetime | None = None
    smoke_check_passes: bool = True
    on_stop: Callable[[], None] = lambda: None
    calls: list[str] = field(default_factory=list)

    def in_progress_runs(self) -> int:
        self.calls.append("in_progress_runs")
        if self.runs_finish_at is None or self.clock.now() >= self.runs_finish_at:
            return 0
        return 1

    def stop(self) -> None:
        self.calls.append("stop")
        self.on_stop()

    def rebuild_and_start(self) -> None:
        self.calls.append("rebuild_and_start")

    def smoke_check(self) -> bool:
        self.calls.append("smoke_check")
        return self.smoke_check_passes

    def service_calls(self) -> list[str]:
        return [call for call in self.calls if call != "in_progress_runs"]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def services(clock: FakeClock) -> FakeServices:
    return FakeServices(clock=clock)


def _update(
    repos: Repos,
    services: FakeServices,
    clock: FakeClock,
    engine: Engine,
    options: UpdateOptions | None = None,
    checkout_dir: Path | None = None,
):
    return update_host(
        GitCheckout(checkout_dir or repos.host),
        services,
        WorktreeUpdateStore(engine),
        options or UpdateOptions(),
        now=clock.now,
        sleep=clock.sleep,
    )


def test_serving_only_release_fast_forwards_without_stopping_services(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    released = repos.release({"serving/task.toml": "auto_train = false\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == released
    assert services.service_calls() == []
    assert WorktreeUpdateStore(sqlite_engine).latest() == record
    assert (record.from_commit, record.to_commit) == (before, released)
    assert (record.method, record.outcome) == (UpdateMethod.SERVING_ONLY, UpdateOutcome.SUCCEEDED)


def test_release_beyond_serving_restarts_the_stack_around_the_move(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    released = repos.release({"serving/task.toml": "auto_train = false\n", "src/app.py": "V = 2\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == released
    assert services.service_calls() == ["stop", "rebuild_and_start", "smoke_check"]
    assert WorktreeUpdateStore(sqlite_engine).latest() == record
    assert (record.from_commit, record.to_commit) == (before, released)
    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.SUCCEEDED)


def test_linked_worktree_is_refused_without_moving_or_recording(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    _git(repos.host, "worktree", "add", "-q", "-b", "feature", str(linked))
    linked_before = _git(linked, "rev-parse", "HEAD")
    repos.release({"src/app.py": "V = 2\n"})

    with pytest.raises(LinkedWorktreeError):
        _update(repos, services, clock, sqlite_engine, checkout_dir=linked)

    assert _git(linked, "rev-parse", "HEAD") == linked_before
    assert services.calls == []
    assert WorktreeUpdateStore(sqlite_engine).latest() is None


def test_runs_that_outlast_the_wait_abort_without_moving(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    released = repos.release({"src/app.py": "V = 2\n"})
    services.runs_finish_at = QUIET_MOMENT + timedelta(hours=2)

    record = _update(
        repos, services, clock, sqlite_engine, UpdateOptions(run_wait_timeout=timedelta(minutes=30))
    )

    assert repos.host_head() == before
    assert services.service_calls() == []
    assert clock.now() - QUIET_MOMENT == timedelta(minutes=30)
    assert WorktreeUpdateStore(sqlite_engine).latest() == record
    assert (record.from_commit, record.to_commit, record.target_commit) == (
        before,
        before,
        released,
    )
    assert record.outcome == UpdateOutcome.ABORTED


def test_downtime_waits_for_the_gap_after_the_next_capture(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    clock.now_value = datetime(2026, 12, 1, 10, 7)
    released = repos.release({"src/app.py": "V = 2\n"})

    record = _update(
        repos, services, clock, sqlite_engine, UpdateOptions(downtime_budget=timedelta(minutes=5))
    )

    assert record.outcome == UpdateOutcome.SUCCEEDED
    assert repos.host_head() == released
    assert clock.now() == datetime(2026, 12, 1, 10, 11)


def test_downtime_longer_than_a_capture_gap_aborts(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    repos.release({"src/app.py": "V = 2\n"})

    record = _update(
        repos, services, clock, sqlite_engine, UpdateOptions(downtime_budget=timedelta(minutes=10))
    )

    assert record.outcome == UpdateOutcome.ABORTED
    assert repos.host_head() == before
    assert services.service_calls() == []


def test_force_updates_at_once_while_runs_are_in_progress(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    clock.now_value = datetime(2026, 12, 1, 10, 9)
    services.runs_finish_at = QUIET_MOMENT + timedelta(hours=2)
    released = repos.release({"src/app.py": "V = 2\n"})

    record = _update(repos, services, clock, sqlite_engine, UpdateOptions(force=True))

    assert (record.outcome, record.forced) == (UpdateOutcome.SUCCEEDED, True)
    assert repos.host_head() == released
    assert clock.now() == datetime(2026, 12, 1, 10, 9)


def test_failed_smoke_check_keeps_the_new_commit_and_names_the_previous_one(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    released = repos.release({"src/app.py": "V = 2\n"})
    services.smoke_check_passes = False

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == released
    assert services.service_calls() == ["stop", "rebuild_and_start", "smoke_check"]
    assert (record.outcome, record.to_commit) == (UpdateOutcome.FAILED, released)
    assert f"--to {before}" in record.detail


def test_rerun_at_the_release_tip_records_up_to_date_and_touches_nothing(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    released = repos.release({"src/app.py": "V = 2\n"})
    _update(repos, services, clock, sqlite_engine)
    services.calls.clear()

    record = _update(repos, services, clock, sqlite_engine)

    assert services.calls == []
    assert (record.from_commit, record.to_commit) == (released, released)
    assert (record.method, record.outcome) == (None, UpdateOutcome.UP_TO_DATE)


def test_moves_back_to_an_earlier_release(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    earlier = repos.host_head()
    released = repos.release({"src/app.py": "V = 2\n"})
    _update(repos, services, clock, sqlite_engine)

    record = _update(repos, services, clock, sqlite_engine, UpdateOptions(to=earlier))

    assert repos.host_head() == earlier
    assert _git(repos.host, "symbolic-ref", "--short", "HEAD") == "main"
    assert (record.from_commit, record.to_commit) == (released, earlier)
    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.SUCCEEDED)


def test_moving_back_across_a_schema_migration_is_refused(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    migrations = "src/shiro_mlops/core/schema_migrations.py"
    repos.release({migrations: 'MIGRATIONS = (SchemaMigration("0001_first", apply),)\n'})
    earlier = repos.release({"src/app.py": "V = 2\n"})
    released = repos.release(
        {
            migrations: (
                "MIGRATIONS = (\n"
                '    SchemaMigration("0001_first", apply),\n'
                '    SchemaMigration(\n        "0002_second", apply\n    ),\n'
                ")\n"
            )
        }
    )
    _update(repos, services, clock, sqlite_engine)
    services.calls.clear()

    record = _update(repos, services, clock, sqlite_engine, UpdateOptions(to=earlier))

    assert repos.host_head() == released
    assert services.service_calls() == []
    assert record.outcome == UpdateOutcome.ABORTED
    assert "0002_second" in record.detail


def test_target_outside_the_release_branch_is_refused(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    _git(repos.author, "checkout", "-q", "-b", "dev")
    unreleased = _commit(repos.author, {"src/app.py": "V = 3\n"})
    _git(repos.author, "push", "-q", "origin", "dev")
    _git(repos.host, "fetch", "-q", "origin", "dev")

    record = _update(repos, services, clock, sqlite_engine, UpdateOptions(to=unreleased))

    assert repos.host_head() == before
    assert record.outcome == UpdateOutcome.ABORTED


def test_commit_made_on_the_host_is_never_discarded(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    _git(repos.host, "config", "user.name", "Host")
    _git(repos.host, "config", "user.email", "host@example.com")
    _git(repos.host, "config", "commit.gpgsign", "false")
    local = _commit(repos.host, {"src/app.py": "VERSION = 'committed on the host'\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == local
    assert record.outcome == UpdateOutcome.ABORTED


def test_uncommitted_changes_abort_without_moving(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    before = repos.host_head()
    repos.release({"serving/task.toml": "auto_train = false\n"})
    (repos.host / "src" / "app.py").write_text("VERSION = 'edited on the host'\n")

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == before
    assert record.outcome == UpdateOutcome.ABORTED
    assert "src/app.py" in record.detail


def _fail_an_update(
    repos: Repos, services: FakeServices, clock: FakeClock, engine: Engine, files: dict[str, str]
) -> str:
    """Release ``files``, let its smoke check fail, and return the commit the host is left on."""
    released = repos.release(files)
    services.smoke_check_passes = False
    assert _update(repos, services, clock, engine).outcome == UpdateOutcome.FAILED
    services.smoke_check_passes = True
    services.calls.clear()
    return released


def test_rerun_after_a_failed_update_restarts_and_checks_the_unmoved_commit(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    released = _fail_an_update(repos, services, clock, sqlite_engine, {"src/app.py": "V = 2\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == released
    assert services.service_calls() == ["stop", "rebuild_and_start", "smoke_check"]
    assert WorktreeUpdateStore(sqlite_engine).latest() == record
    assert (record.from_commit, record.to_commit) == (released, released)
    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.SUCCEEDED)


def test_rerun_after_a_failed_update_waits_for_the_capture_gap(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    _fail_an_update(repos, services, clock, sqlite_engine, {"src/app.py": "V = 2\n"})
    clock.now_value = datetime(2026, 12, 1, 10, 7)

    _update(
        repos, services, clock, sqlite_engine, UpdateOptions(downtime_budget=timedelta(minutes=5))
    )

    assert clock.now() == datetime(2026, 12, 1, 10, 11)


def test_rerun_that_fails_again_does_not_suggest_moving_back_to_the_same_commit(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    released = _fail_an_update(repos, services, clock, sqlite_engine, {"src/app.py": "V = 2\n"})
    services.smoke_check_passes = False

    record = _update(repos, services, clock, sqlite_engine)

    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.FAILED)
    assert (record.from_commit, record.to_commit) == (released, released)
    assert "smoke check failed" in record.detail
    assert f"--to {released}" not in record.detail


def test_serving_only_release_after_a_failed_update_restarts_the_stack(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    _fail_an_update(repos, services, clock, sqlite_engine, {"src/app.py": "V = 2\n"})
    released = repos.release({"serving/task.toml": "auto_train = false\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert repos.host_head() == released
    assert services.service_calls() == ["stop", "rebuild_and_start", "smoke_check"]
    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.SUCCEEDED)


def test_moving_back_over_serving_changes_after_a_failed_update_restarts_the_stack(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    earlier = repos.release({"src/app.py": "V = 2\n"})
    _fail_an_update(
        repos, services, clock, sqlite_engine, {"serving/task.toml": "auto_train = false\n"}
    )

    record = _update(repos, services, clock, sqlite_engine, UpdateOptions(to=earlier))

    assert repos.host_head() == earlier
    assert services.service_calls() == ["stop", "rebuild_and_start", "smoke_check"]
    assert (record.method, record.outcome) == (UpdateMethod.FULL, UpdateOutcome.SUCCEEDED)


def test_serving_only_release_after_the_repair_stops_nothing(
    repos: Repos, services: FakeServices, clock: FakeClock, sqlite_engine: Engine
) -> None:
    _fail_an_update(repos, services, clock, sqlite_engine, {"src/app.py": "V = 2\n"})
    _update(repos, services, clock, sqlite_engine)
    services.calls.clear()
    repos.release({"serving/task.toml": "auto_train = false\n"})

    record = _update(repos, services, clock, sqlite_engine)

    assert services.calls == []
    assert (record.method, record.outcome) == (UpdateMethod.SERVING_ONLY, UpdateOutcome.SUCCEEDED)


@pytest.fixture
def host_command(
    repos: Repos,
    services: FakeServices,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], int]:
    """``main --force`` in the host's checkout, on the fake stack and the test database."""

    def ensure_schema(engine: Engine) -> None:
        services.calls.append("ensure_schema")

    monkeypatch.chdir(repos.host)
    monkeypatch.setattr(host_update, "get_timescale_engine", lambda: sqlite_engine)
    monkeypatch.setattr(host_update, "ensure_timescale_hypertables", ensure_schema)
    monkeypatch.setattr(host_update, "ComposeServices", lambda repo_root: services)
    return lambda: main(["--force"])


def test_run_started_during_another_is_refused_and_touches_nothing(
    repos: Repos,
    services: FakeServices,
    sqlite_engine: Engine,
    host_command: Callable[[], int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = repos.host_head()
    released = repos.release({"src/app.py": "V = 2\n"})
    second_run: list[object] = []

    def start_second_run() -> None:
        services.on_stop = lambda: None
        second_run.append(host_command())
        second_run.append(repos.host_head())
        second_run.append(WorktreeUpdateStore(sqlite_engine).latest())

    services.on_stop = start_second_run

    first_exit_code = host_command()

    assert second_run == [3, before, None]
    assert "another host update is running" in capsys.readouterr().err
    assert services.calls == ["ensure_schema", "stop", "rebuild_and_start", "smoke_check"]
    assert first_exit_code == 0
    assert repos.host_head() == released


def test_killed_run_leaves_no_lock_behind(repos: Repos, host_command: Callable[[], int]) -> None:
    holder_code = (
        "import time\n"
        "from pathlib import Path\n"
        "from shiro_mlops.deployment.git_checkout import GitCheckout\n"
        "from shiro_mlops.deployment.host_update import exclusive_run\n"
        "with exclusive_run(GitCheckout(Path.cwd())):\n"
        "    print('held', flush=True)\n"
        "    time.sleep(60)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", holder_code], cwd=repos.host, stdout=subprocess.PIPE, text=True
    ) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        while_held = host_command()
        holder.kill()

    after_kill = host_command()

    assert (while_held, after_kill) == (3, 0)
