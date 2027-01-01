"""The import lock: one import or rebuild at a time per target database (ADR-0021 §2.4)."""

import fcntl
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

POLL_SECONDS = 1.0

# SYNC(src/shiro_mlops/core/schema_migrations.py): must differ from _MIGRATION_LOCK_KEY, or an
# import would keep every process that starts up from setting up the schema until it ends.
IMPORT_LOCK_KEY = 2960_0021


@dataclass(frozen=True)
class Deadline:
    """When an import must stop, on a clock that only moves forward; without a limit, never."""

    monotonic: Callable[[], float]
    ends_at: float | None

    @classmethod
    def starting_now(cls, limit: timedelta | None, monotonic: Callable[[], float]) -> "Deadline":
        return cls(monotonic, None if limit is None else monotonic() + limit.total_seconds())

    def passed(self) -> bool:
        return self.ends_at is not None and self.monotonic() >= self.ends_at

    def wait_seconds(self, longest: float) -> float:
        """``longest``, or what is left before the deadline if that is shorter."""
        if self.ends_at is None:
            return longest
        return max(0.0, min(longest, self.ends_at - self.monotonic()))


@contextmanager
def import_lock(
    engine: Engine, deadline: Deadline, sleep: Callable[[float], None]
) -> Iterator[Connection | None]:
    """Hold the database's import lock and yield the connection to import on.

    Waits for the lock until the deadline and then yields ``None``. On TimescaleDB the lock is a
    session-level advisory lock of the yielded connection. Every write goes through that same
    connection, so an import that loses it loses its writes too, never only its lock. SQLite has
    no advisory locks and uses ``flock`` on a file beside the database.
    """
    with engine.connect() as conn:
        holding = _sqlite_file_lock if conn.dialect.name == "sqlite" else _advisory_lock
        with holding(conn, deadline, sleep) as held:
            yield conn if held else None


@contextmanager
def _advisory_lock(
    conn: Connection, deadline: Deadline, sleep: Callable[[float], None]
) -> Iterator[bool]:
    def acquire() -> bool:
        with conn.begin():
            return bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": IMPORT_LOCK_KEY}
                ).scalar_one()
            )

    if not _acquired(acquire, deadline, sleep):
        yield False
        return
    try:
        yield True
    finally:
        _release_advisory_lock(conn)


# WHY-NOT(_release_advisory_lock): closing the connection is not enough. The pool keeps the
# session, and with it the lock, so a connection that cannot unlock is thrown away instead.
def _release_advisory_lock(conn: Connection) -> None:
    try:
        with conn.begin():
            conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": IMPORT_LOCK_KEY})
    except SQLAlchemyError:
        logger.warning("Closing the import's connection to release its lock", exc_info=True)
        conn.invalidate()


@contextmanager
def _sqlite_file_lock(
    conn: Connection, deadline: Deadline, sleep: Callable[[float], None]
) -> Iterator[bool]:
    with conn.begin():
        database_file = conn.execute(text("PRAGMA database_list")).all()[0].file
    if not database_file:
        yield True
        return
    descriptor = os.open(f"{database_file}.import.lock", os.O_RDWR | os.O_CREAT, 0o666)

    def acquire() -> bool:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    try:
        yield _acquired(acquire, deadline, sleep)
    finally:
        os.close(descriptor)


def _acquired(
    acquire: Callable[[], bool], deadline: Deadline, sleep: Callable[[float], None]
) -> bool:
    while not acquire():
        if deadline.passed():
            return False
        sleep(deadline.wait_seconds(POLL_SECONDS))
    return True
