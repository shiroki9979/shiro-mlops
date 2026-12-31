"""Opt-in raw-response import acceptance against a local TimescaleDB (ADR-0021 §2.4).

Imports and rebuilds empty tables, so every test runs in a schema of its own.
"""

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from tests.scenarios.raw_import import SCENARIOS

TIMESCALE_INTEGRATION_URI_ENV = "TIMESCALE_INTEGRATION_URI"
SCHEMA = "raw_import_acceptance"


@pytest.fixture
def engine() -> Iterator[Engine]:
    uri = os.getenv(TIMESCALE_INTEGRATION_URI_ENV)
    if uri is None:
        pytest.skip(f"Set {TIMESCALE_INTEGRATION_URI_ENV} to run TimescaleDB integration tests.")
    owner = get_timescale_engine(uri)
    isolated = get_timescale_engine(
        uri, connect_args={"options": f"-c search_path={SCHEMA},public -c timezone=Asia/Taipei"}
    )
    try:
        with owner.begin() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
            connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            connection.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        ensure_timescale_hypertables(isolated)
        yield isolated
    finally:
        isolated.dispose()
        with owner.begin() as connection:
            connection.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        owner.dispose()


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_raw_import_on_timescaledb(scenario: str, engine: Engine) -> None:
    SCENARIOS[scenario](engine)
