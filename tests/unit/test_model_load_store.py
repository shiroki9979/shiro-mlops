"""The model load log: one append-only row per attempt of the API to load an activated model."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.model_load_store import LoadOutcome, ModelLoad, ModelLoadStore

TASK = "sample_task"
SHA = "a" * 64
AT = datetime(2026, 12, 2, 0, 10)


def _load(*, reason: str | None = None, sha256: str = SHA) -> ModelLoad:
    return ModelLoad(
        task_id=TASK,
        model_sha256=sha256,
        activation_id=7,
        outcome=LoadOutcome.LOADED if reason is None else LoadOutcome.FAILED,
        reason=reason,
        attempted_at=AT,
    )


def test_a_failed_load_keeps_its_reason(sqlite_engine: Engine) -> None:
    store = ModelLoadStore(sqlite_engine)

    recorded = store.append(_load(reason="not servable: no declaration.json"))

    assert store.history(TASK) == (recorded,)
    assert recorded.load == _load(reason="not servable: no declaration.json")


def test_the_latest_load_of_a_task_is_its_newest_attempt(sqlite_engine: Engine) -> None:
    store = ModelLoadStore(sqlite_engine)
    first = store.append(_load(reason="not servable"))
    second = store.append(_load(sha256="b" * 64))

    assert store.latest(TASK) == second
    assert store.history(TASK) == (first, second)
    assert store.latest("other_task") is None


def test_a_recorded_load_is_stamped_by_the_store_clock(sqlite_engine: Engine) -> None:
    store = ModelLoadStore(sqlite_engine, clock=lambda: AT)

    recorded = store.record(TASK, SHA, activation_id=7, reason=None)

    assert recorded.load == _load()


@pytest.mark.parametrize(
    ("outcome", "reason"), [(LoadOutcome.LOADED, "why"), (LoadOutcome.FAILED, None)]
)
def test_a_load_fails_exactly_when_it_has_a_reason(
    outcome: LoadOutcome, reason: str | None
) -> None:
    with pytest.raises(ValueError, match="reason"):
        ModelLoad(TASK, SHA, 7, outcome, reason, AT)


@pytest.mark.parametrize(
    "statement", ["UPDATE model_load SET reason = NULL", "DELETE FROM model_load"]
)
def test_model_loads_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    ModelLoadStore(sqlite_engine).append(_load(reason="not servable"))

    with pytest.raises(DatabaseError, match="model_load is append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))
