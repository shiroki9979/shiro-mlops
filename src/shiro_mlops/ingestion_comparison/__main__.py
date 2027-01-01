"""Compare two databases by hand: ``python -m shiro_mlops.ingestion_comparison``."""

import sys

from shiro_mlops.ingestion_comparison.cli import main

if __name__ == "__main__":
    sys.exit(main())
