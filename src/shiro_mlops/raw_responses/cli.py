"""``python -m shiro_mlops.raw_responses``: fetch one source into a local directory.

CWA sources read the key from the ``CWA_API_KEY`` environment variable; Taipower sources need
nothing. ``Settings`` is never read.
"""

import argparse
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from shiro_mlops import __version__
from shiro_mlops.raw_responses.destinations import LocalDirectoryDestination
from shiro_mlops.raw_responses.fetch import FetchFailedError, fetch_source, utc_now
from shiro_mlops.raw_responses.http import Transport, UrllibTransport
from shiro_mlops.raw_responses.objects import Origin
from shiro_mlops.raw_responses.sources import load_sources

CWA_API_KEY_ENV = "CWA_API_KEY"


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] = os.environ,
    transport: Transport | None = None,
    clock: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch the chosen source; print each written key; 1 when no response passed its check."""
    sources = load_sources()
    parser = argparse.ArgumentParser(
        prog="python -m shiro_mlops.raw_responses",
        description="Fetch one external source and write its raw responses under a directory.",
    )
    parser.add_argument("--source", required=True, choices=sorted(sources))
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    source = sources[args.source]
    api_key = environ.get(CWA_API_KEY_ENV) or None
    if source.requires_cwa_api_key and api_key is None:
        parser.error(f"{source.id} needs the {CWA_API_KEY_ENV} environment variable")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        result = fetch_source(
            source,
            destination=LocalDirectoryDestination(args.output_dir),
            origin=Origin.LOCAL_FETCH,
            code_version=__version__,
            transport=transport or UrllibTransport(),
            api_key=api_key if source.requires_cwa_api_key else None,
            clock=clock,
            sleep=sleep,
        )
    except FetchFailedError as error:
        print(error, file=sys.stderr)
        return 1
    for key in result.keys:
        print(key)
    return 0
