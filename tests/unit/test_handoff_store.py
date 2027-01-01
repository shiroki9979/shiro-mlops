"""The hand-off log: one append-only row per ``submit`` of a hand-off package."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.handoff_store import Handoff, HandoffStore

TASK = "sample_task"
SHA = "a" * 64
FREEZE = "f" * 64
REVISION = "e" * 40
SUBMITTED_AT = datetime(2026, 12, 2, 9, 30)


def _record(store: HandoffStore, sha256: str = SHA, *, on_dev: bool = True, freeze: str = FREEZE):
    return store.record(
        TASK,
        sha256,
        source_revision=REVISION,
        freeze_sha256=freeze,
        source_revision_on_dev=on_dev,
    )


def test_a_submission_records_the_ancestry_check_and_is_stamped_by_the_store_clock(
    sqlite_engine: Engine,
) -> None:
    store = HandoffStore(sqlite_engine, clock=lambda: SUBMITTED_AT)

    recorded = _record(store, on_dev=False)

    assert recorded.handoff == Handoff(
        task_id=TASK,
        model_sha256=SHA,
        source_revision=REVISION,
        freeze_sha256=FREEZE,
        source_revision_on_dev=False,
        submitted_at=SUBMITTED_AT,
    )
    assert store.for_model(SHA) == (recorded,)


def test_submissions_read_oldest_first_by_model_by_freeze_and_in_all(
    sqlite_engine: Engine,
) -> None:
    store = HandoffStore(sqlite_engine, clock=lambda: SUBMITTED_AT)
    first = _record(store)
    other = _record(store, "b" * 64, freeze="d" * 64)
    again = _record(store)

    assert store.for_model(SHA) == (first, again)
    assert store.referencing_freeze(FREEZE) == (first, again)
    assert store.history() == (first, other, again)


@pytest.mark.parametrize(
    "statement",
    ["UPDATE model_handoff SET source_revision_on_dev = 1", "DELETE FROM model_handoff"],
)
def test_hand_offs_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    _record(HandoffStore(sqlite_engine))

    with pytest.raises(DatabaseError, match="model_handoff is append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))


def test_a_malformed_sha256_is_refused_before_writing() -> None:
    with pytest.raises(ValueError, match="model_sha256"):
        Handoff(
            task_id=TASK,
            model_sha256="A" * 64,
            source_revision=REVISION,
            freeze_sha256=FREEZE,
            source_revision_on_dev=True,
            submitted_at=SUBMITTED_AT,
        )
