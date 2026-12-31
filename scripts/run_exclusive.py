"""Run a command while holding an exclusive lock on a file, so runs of it take turns.

`make test` runs the whole suite in parallel across every core; two at once on one machine
starve each other. Holding a lock on a file every worktree names makes the second run wait
for the first instead.

Usage: run_exclusive.py LOCK_FILE -- COMMAND [ARG ...]
Exit status: the command's, or 2 for a usage error.
"""

from __future__ import annotations

import argparse
import fcntl
import subprocess
import sys
from pathlib import Path
from typing import TextIO


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with Path(args.lock_file).open("a") as lock:
        acquire(lock, args.lock_file)
        return run(args.command)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lock_file", help="the file every run of the command locks")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run")
    args = parser.parse_args(argv)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if not args.command:
        parser.error("a command to run is required after --")
    return args


def acquire(lock: TextIO, name: str) -> None:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"Another run holds {name}; waiting for it to finish", file=sys.stderr, flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)


def run(command: list[str]) -> int:
    """Run the command; Ctrl-C reaches it too, so wait for it to exit before releasing the lock."""
    process = subprocess.Popen(command)
    try:
        return process.wait()
    except KeyboardInterrupt:
        return process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
