"""Run one import by hand: ``python -m shiro_mlops.raw_import``."""

import sys

from shiro_mlops.raw_import.cli import main

if __name__ == "__main__":
    sys.exit(main())
