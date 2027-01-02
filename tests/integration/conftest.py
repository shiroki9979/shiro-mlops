"""Shared fixtures for the TimescaleDB tests, which scripts/run_timescaledb_tests.sh runs."""

import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url

from shiro_mlops.core.database import ensure_timescale_hypertables, get_timescale_engine
from tests.run_start_imports import ImportingStack, enable_importing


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
    with _schema_of_its_own(data_explorer_timescaledb_engine) as engine:
        yield engine


@pytest.fixture
def import_timescaledb_engine() -> Iterator[Engine]:
    """A migrated schema of its own for tests that empty the ingestion tables."""
    with _migrated_schema() as engine:
        yield engine


@pytest.fixture
def second_import_timescaledb_engine() -> Iterator[Engine]:
    """Another migrated schema, for tests that compare two databases."""
    with _migrated_schema() as engine:
        yield engine


@contextmanager
def _migrated_schema() -> Iterator[Engine]:
    uri = os.getenv("TIMESCALE_INTEGRATION_URI")
    if uri is None:
        pytest.skip("Set TIMESCALE_INTEGRATION_URI to run TimescaleDB integration tests.")
    owner = get_timescale_engine(uri)
    try:
        with owner.begin() as connection:
            connection.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
        with _schema_of_its_own(owner, "-c timezone=Asia/Taipei") as engine:
            ensure_timescale_hypertables(engine)
            yield engine
    finally:
        owner.dispose()


@contextmanager
def _schema_of_its_own(owner: Engine, options: str = "") -> Iterator[Engine]:
    schema = f"isolated_{uuid4().hex}"
    with owner.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = get_timescale_engine(
        owner.url.render_as_string(hide_password=False),
        connect_args={"options": f"-c search_path={schema},public {options}"},
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with owner.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))


@pytest.fixture
def importing(monkeypatch: pytest.MonkeyPatch) -> ImportingStack:
    """A stack whose Dagster runs import, from objects the test adds."""
    return enable_importing(monkeypatch)
