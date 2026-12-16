"""The gate verdict log: one append-only row per evaluation of a candidate against an opponent."""

from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError

from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import GateVerdict, GateVerdictStore, Verdict

TASK = "sample_task"
CANDIDATE = "a" * 64
OPPONENT = "b" * 64


def _verdict(
    verdict: Verdict = Verdict.PASSED,
    *,
    opponent: str | None = OPPONENT,
    candidate: str = CANDIDATE,
    task_id: str = TASK,
) -> GateVerdict:
    return GateVerdict(
        task_id=task_id,
        candidate_sha256=candidate,
        candidate_provenance=Provenance.PLATFORM,
        opponent_sha256=opponent,
        verdict=verdict,
        scorer_version=1,
        core_metric="mape",
        tolerance=0.05,
        candidate_core_metric=5.2,
        opponent_core_metric=5.0 if opponent else None,
        naive_core_metric=7.5,
        window_start=datetime(2026, 11, 18, 0, 15),
        window_end=datetime(2026, 12, 1, 23, 15),
        report={"reason": "within tolerance", "candidate": {"admitted_origins": 336}},
        evaluated_at=datetime(2026, 12, 2, 0, 20),
    )


def test_a_verdict_reads_back_with_its_report(sqlite_engine: Engine) -> None:
    store = GateVerdictStore(sqlite_engine)

    recorded = store.append(_verdict())

    assert store.for_candidate(TASK, CANDIDATE) == (recorded,)
    assert recorded.verdict == _verdict()


def test_a_verdict_against_the_naive_baseline_has_no_opponent(sqlite_engine: Engine) -> None:
    store = GateVerdictStore(sqlite_engine)

    store.append(_verdict(opponent=None))

    (recorded,) = store.for_candidate(TASK, CANDIDATE)
    assert recorded.verdict == _verdict(opponent=None)


def test_verdicts_read_per_candidate_and_per_task_oldest_first(sqlite_engine: Engine) -> None:
    store = GateVerdictStore(sqlite_engine)
    first = store.append(_verdict(Verdict.INCONCLUSIVE))
    other = store.append(_verdict(candidate="c" * 64))
    store.append(_verdict(task_id="other_task"))
    second = store.append(_verdict())

    assert store.for_candidate(TASK, CANDIDATE) == (first, second)
    assert store.history(TASK) == (first, other, second)
    assert store.get(other.id) == other
    assert store.get(second.id + 100) is None


def test_a_candidate_is_named_by_its_full_sha256() -> None:
    with pytest.raises(ValueError, match="candidate_sha256"):
        _verdict(candidate="ABC")


@pytest.mark.parametrize(
    "statement", ["UPDATE gate_verdict SET verdict = 'failed'", "DELETE FROM gate_verdict"]
)
def test_gate_verdicts_can_only_be_appended(sqlite_engine: Engine, statement: str) -> None:
    GateVerdictStore(sqlite_engine).append(_verdict())

    with pytest.raises(DatabaseError, match="gate_verdict is append-only"):
        with sqlite_engine.begin() as connection:
            connection.execute(text(statement))
