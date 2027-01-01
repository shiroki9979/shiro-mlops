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


def _update(from_commit: str, to_commit: str, outcome: UpdateOutcome) -> WorktreeUpdate:
    return WorktreeUpdate(
        from_commit=from_commit,
        to_commit=to_commit,
        target_commit=to_commit,
        method=UpdateMethod.FULL,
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
