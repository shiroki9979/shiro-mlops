"""The gate's winning rules on scores already computed (ADR-0020 §2.3, the spec's examples).

``judge`` is the rule #482 and the lab's gate preview share; the evaluation that feeds
it is tested through the runner in tests/integration/test_evaluation_gate.py.
"""

import pytest

from shiro_mlops.data.activation_store import Provenance
from shiro_mlops.data.gate_verdict_store import Verdict
from shiro_mlops.ml_tasks.gate import Standing, WinRule, judge

LOWER = {"higher_is_better": False}
HIGHER = {"higher_is_better": True}


def _judge(candidate: Standing, opponent: Standing, provenance=Provenance.PLATFORM, **rule):
    return judge(
        candidate,
        opponent,
        WinRule(provenance, rule["higher_is_better"], tolerance=0.05),
        enough_window=rule.get("enough_window", True),
        enough_pairs=rule.get("enough_pairs", True),
    ).verdict


@pytest.mark.parametrize(("candidate", "verdict"), [(5.20, Verdict.PASSED), (5.30, Verdict.FAILED)])
def test_platform_results_need_only_be_non_inferior_on_a_lower_is_better_metric(
    candidate: float, verdict: Verdict
) -> None:
    assert _judge(Standing(candidate, 336), Standing(5.00, 336), **LOWER) is verdict


def test_platform_results_need_only_be_non_inferior_on_a_higher_is_better_metric() -> None:
    assert _judge(Standing(0.77, 336), Standing(0.80, 336), **HIGHER) is Verdict.PASSED
    assert _judge(Standing(0.75, 336), Standing(0.80, 336), **HIGHER) is Verdict.FAILED


def test_a_platform_result_that_ties_wins_since_it_is_newer() -> None:
    assert _judge(Standing(5.00, 336), Standing(5.00, 336), **LOWER) is Verdict.PASSED


@pytest.mark.parametrize(("candidate", "verdict"), [(5.00, Verdict.FAILED), (4.99, Verdict.PASSED)])
def test_a_handoff_must_be_strictly_better(candidate: float, verdict: Verdict) -> None:
    assert (
        _judge(Standing(candidate, 336), Standing(5.00, 336), Provenance.HANDOFF, **LOWER)
        is verdict
    )


def test_a_handoff_must_be_strictly_better_on_a_higher_is_better_metric() -> None:
    assert (
        _judge(Standing(0.80, 336), Standing(0.80, 336), Provenance.HANDOFF, **HIGHER)
        is Verdict.FAILED
    )


def test_a_candidate_admitted_at_fewer_origins_fails_whatever_its_core_metric() -> None:
    """336 origins: the opponent passes the input gate at 310, the candidate at 300."""
    assert _judge(Standing(1.00, 300), Standing(5.00, 310), **LOWER) is Verdict.FAILED


def test_far_fewer_admitted_origins_fail_even_when_the_common_pairs_are_too_few() -> None:
    """Admitted at 50 origins against the opponent's 310 in a window long enough: the
    common origins span too few days for pairs, yet the lower availability alone loses
    (spec #479)."""
    assert (
        _judge(Standing(1.00, 50), Standing(5.00, 310), enough_pairs=False, **LOWER)
        is Verdict.FAILED
    )


@pytest.mark.parametrize(("candidate", "opponent"), [(2, 3), (0, 1), (200, 240)])
def test_a_window_too_short_for_the_opponent_is_inconclusive_whatever_the_availability(
    candidate: int, opponent: int
) -> None:
    """Too few days of origins the opponent was admitted at (10 days after the cutoffs,
    or a handful of origins): the data are lacking, not the candidate (ADR-0020 §2.3)."""
    assert (
        _judge(
            Standing(1.00, candidate),
            Standing(5.00, opponent),
            enough_window=False,
            enough_pairs=False,
            **LOWER,
        )
        is Verdict.INCONCLUSIVE
    )


def test_too_few_days_of_common_pairs_is_inconclusive_when_availability_does_not_decide() -> None:
    assert (
        _judge(Standing(1.00, 310), Standing(5.00, 310), enough_pairs=False, **LOWER)
        is Verdict.INCONCLUSIVE
    )


def test_a_core_metric_the_window_cannot_support_is_inconclusive_not_failed() -> None:
    assert _judge(Standing(None, 336), Standing(0.80, 336), **HIGHER) is Verdict.INCONCLUSIVE


def test_the_naive_baseline_is_never_refused_so_availability_is_not_judged() -> None:
    assert _judge(Standing(4.0, 100), Standing(9.0), **LOWER) is Verdict.PASSED


def test_a_candidate_outside_the_contracts_necessary_condition_fails() -> None:
    """The anomaly flag caps false positives: an unqualified candidate loses."""
    unqualified = Standing(0.95, 336, qualified=False)
    assert _judge(unqualified, Standing(0.80, 336), **HIGHER) is Verdict.FAILED
