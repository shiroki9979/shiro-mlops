"""Pytest workers of a parallel run (``-n``) must not each start a thread per core."""

import os

import pytest


@pytest.mark.skipif("PYTEST_XDIST_WORKER" not in os.environ, reason="only for parallel runs (-n)")
@pytest.mark.parametrize("variable", ["OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"])
def test_a_parallel_run_limits_the_maths_threads_of_each_worker(variable: str) -> None:
    assert variable in os.environ
