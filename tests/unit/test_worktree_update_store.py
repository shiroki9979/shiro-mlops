"""The worktree update log is the host's record of which commit it runs (ADR-0020 §2.8)."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.worktree_update_store import (
    UpdateMethod,
    UpdateOutcome,
    WorktreeUpdate,
    WorktreeUpdateStore,
)

OLD = "a" * 40
NEW = "b" * 40


def _update(
    from_commit: str,
    to_commit: str,
    outcome: UpdateOutcome,
    method: UpdateMethod | None = UpdateMethod.FULL,
) -> WorktreeUpdate:
    return WorktreeUpdate(
        from_commit=from_commit,
        to_commit=to_commit,
        target_commit=to_commit,
        method=method,
        outcome=outcome,
        forced=False,
        detail="",
        updated_at=datetime(2026, 12, 1, 9, 30),
    )


def test_empty_log_has_no_latest_commit(sqlite_engine: Engine) -> None:
    store = WorktreeUpdateStore(sqlite_engine)

    assert store.latest() is None
    assert store.latest_commit() is None


def test_latest_commit_is_the_commit_after_the_newest_record(sqlite_engine: Engine) -> None:
    store = WorktreeUpdateStore(sqlite_engine)
    first = _update(OLD, OLD, UpdateOutcome.UP_TO_DATE)
    second = _update(OLD, NEW, UpdateOutcome.FAILED)

    store.append(first)
    store.append(second)

    assert store.latest() == second
    assert store.latest_commit() == NEW


FAILED = _update(OLD, NEW, UpdateOutcome.FAILED)
REPAIRED = _update(NEW, NEW, UpdateOutcome.SUCCEEDED)
SERVING_ONLY = _update(NEW, NEW, UpdateOutcome.SUCCEEDED, UpdateMethod.SERVING_ONLY)
UP_TO_DATE = _update(NEW, NEW, UpdateOutcome.UP_TO_DATE, method=None)
ABORTED = _update(NEW, NEW, UpdateOutcome.ABORTED)


@pytest.mark.parametrize(
    ("records", "unresolved"),
    [
        pytest.param([], False, id="no_record"),
        pytest.param([REPAIRED, UP_TO_DATE], False, id="never_failed"),
        pytest.param([REPAIRED, FAILED], True, id="failed_after_a_full_update"),
        pytest.param([FAILED, UP_TO_DATE], True, id="up_to_date_does_not_resolve"),
        pytest.param([FAILED, ABORTED], True, id="aborted_does_not_resolve"),
        pytest.param([FAILED, SERVING_ONLY], True, id="serving_only_does_not_resolve"),
        pytest.param([FAILED, REPAIRED, SERVING_ONLY], False, id="full_success_resolves"),
    ],
)
def test_failure_stays_unresolved_until_a_full_update_succeeds(
    sqlite_engine: Engine, records: list[WorktreeUpdate], unresolved: bool
) -> None:
    store = WorktreeUpdateStore(sqlite_engine)
    for record in records:
        store.append(record)

    assert store.has_unresolved_failure() is unresolved


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE worktree_update SET to_commit = 'c'",
        "DELETE FROM worktree_update",
    ],
)
def test_records_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    store = WorktreeUpdateStore(sqlite_engine)
    record = _update(OLD, NEW, UpdateOutcome.SUCCEEDED)
    store.append(record)

    with pytest.raises(DatabaseError, match="append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))

    assert store.latest() == record
