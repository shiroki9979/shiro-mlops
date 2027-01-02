"""Run one backfill action by hand: ``python -m shiro_mlops.raw_backfill``."""

import sys

from shiro_mlops.raw_backfill.cli import main

if __name__ == "__main__":
    sys.exit(main())
