"""Comparisons of two SQLite databases' ingestion tables.

tests/integration/test_timescaledb_ingestion_comparison.py runs the same scenarios on TimescaleDB.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from tests.scenarios.ingestion_comparison import SCENARIOS, Databases


@pytest.fixture
def databases(tmp_path: Path) -> Iterator[Databases]:
    engines = [get_timescale_engine(f"sqlite:///{tmp_path / name}.db") for name in ("a", "b")]
    for engine in engines:
        ensure_timescale_hypertables(engine)
    yield Databases(*engines)
    for engine in engines:
        engine.dispose()


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ingestion_comparison(scenario: str, databases: Databases) -> None:
    SCENARIOS[scenario](databases)
