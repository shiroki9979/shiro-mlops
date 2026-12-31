"""Shared fixtures for opt-in integration acceptance."""

import os
from collections.abc import Generator, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine

ISOLATED_SCHEMA = "isolated_acceptance"


@pytest.fixture
def data_explorer_timescaledb_engine(
    request: pytest.FixtureRequest,
) -> Generator[Engine, None, None]:
    uri = os.getenv("DATA_EXPLORER_TIMESCALE_URI")
    if not uri:
        pytest.skip("Set DATA_EXPLORER_TIMESCALE_URI for the isolated local acceptance database")
    url = make_url(uri)
    if url.host not in {"localhost", "127.0.0.1"} or url.database != "pagination_acceptance":
        pytest.fail("Acceptance URI must point to local pagination_acceptance database")

    timezone = getattr(request, "param", "UTC")
    engine = get_timescale_engine(uri, connect_args={"options": f"-c timezone={timezone}"})
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
            ).scalar_one_or_none()
        ensure_timescale_hypertables(engine)
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def isolated_schema_engine(data_explorer_timescaledb_engine: Engine) -> Iterator[Engine]:
    """An engine whose tables live in a schema of their own, so no other test's rows show."""
    with data_explorer_timescaledb_engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {ISOLATED_SCHEMA}"))
    engine = get_timescale_engine(
        data_explorer_timescaledb_engine.url.render_as_string(hide_password=False),
        connect_args={"options": f"-c search_path={ISOLATED_SCHEMA},public"},
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with data_explorer_timescaledb_engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {ISOLATED_SCHEMA} CASCADE"))
