"""The database a command line names, opened without ever printing its password."""

import argparse
from pathlib import Path

from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import ArgumentError

from shiro_mlops.core.database import get_timescale_engine


def engine_of_argument(parser: argparse.ArgumentParser, option: str, uri: str | None) -> Engine:
    """The engine of ``option``'s URI, or of the configured database when it is ``None``.

    Anything that is not a database URI ends the command as a wrong call.
    """
    if uri == "":
        parser.error(f"{option} is empty")
    try:
        engine = get_timescale_engine(uri)
    # WHY-NOT(ValueError): with an unescaped "@" and ":" in the password SQLAlchemy takes part of it
    # for the port. Neither error's message is printed; both may quote the password.
    except (ArgumentError, ValueError):
        parser.error(f"{option} is not a database URI")
    if _holds_part_of_the_password(engine.url):
        parser.error(f'{option} is not a database URI: write an "@" in the password as %40')
    return engine


def existing_database_of_argument(
    parser: argparse.ArgumentParser, option: str, uri: str | None
) -> Engine:
    """``engine_of_argument`` for a command that only reads: a missing SQLite file is a wrong call."""
    engine = engine_of_argument(parser, option, uri)
    file = engine.url.database
    # WHY-NOT(is_file): connecting would create a missing SQLite file, a write where only reading
    # is promised, and an empty database would then be read as one without problems.
    if engine.dialect.name == "sqlite" and not (file and Path(file).is_file()):
        parser.error(f"{option} names no existing SQLite file")
    return engine


def shown_database(engine: Engine) -> str:
    """The database's URI without its password, which its query may hold as well."""
    return engine.url.set(query={}).render_as_string(hide_password=True)


def _holds_part_of_the_password(url: URL) -> bool:
    """Whether an unescaped "@" in the password put the rest of it into the host or the database."""
    return url.password is not None and "@" in f"{url.host}{url.database}"
