"""Git operations on one checkout, run through the ``git`` CLI."""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(RuntimeError):
    """A git command failed; the message carries git's own error output."""


class GitCheckout:
    """One git working tree: a main checkout or a linked worktree of ``git worktree add``."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.directory, capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            raise GitError(f"git {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout.strip()

    def _succeeds(self, *args: str) -> bool:
        result = subprocess.run(
            ["git", *args], cwd=self.directory, capture_output=True, text=True, check=False
        )
        return result.returncode == 0

    def is_linked_worktree(self) -> bool:
        """True in a linked worktree: its git dir is not the repository's common git dir."""
        git_dir = self._git("rev-parse", "--path-format=absolute", "--git-dir")
        return Path(git_dir).resolve() != self.common_dir()

    def main_checkout(self) -> GitCheckout:
        """The repository's main checkout, wherever this checkout is."""
        return GitCheckout(self.common_dir().parent)

    def common_dir(self) -> Path:
        """The git directory every working tree of the repository shares."""
        return Path(self._git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD")

    def branch(self) -> str | None:
        """The checked-out branch, or ``None`` on a detached HEAD."""
        if not self._succeeds("symbolic-ref", "-q", "HEAD"):
            return None
        return self._git("symbolic-ref", "--short", "HEAD")

    def uncommitted_changes(self) -> list[str]:
        """``git status --porcelain`` lines: modified, staged and untracked, not ignored."""
        output = self._git("status", "--porcelain")
        return output.splitlines() if output else []

    def fetch(self, remote: str, branch: str) -> None:
        self._git("fetch", "-q", remote, branch)

    def resolve(self, revision: str) -> str | None:
        """The full commit SHA of ``revision``, or ``None`` when it names no commit."""
        if not self._succeeds("rev-parse", "-q", "--verify", f"{revision}^{{commit}}"):
            return None
        return self._git("rev-parse", "--verify", f"{revision}^{{commit}}")

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """True when ``ancestor`` is reachable from ``descendant``, including equal."""
        return self._succeeds("merge-base", "--is-ancestor", ancestor, descendant)

    def changed_paths(self, start: str, end: str) -> list[str]:
        """Paths that differ between two commits; a rename lists both of its paths."""
        output = self._git("diff", "--name-only", "--no-renames", start, end)
        return output.splitlines() if output else []

    def commits_between(self, start: str, end: str) -> int:
        """How many commits ``end`` has that ``start`` lacks."""
        return int(self._git("rev-list", "--count", f"{start}..{end}"))

    def file_at(self, revision: str, path: str) -> str | None:
        """A file's content at ``revision``, or ``None`` when it does not exist there."""
        if not self._succeeds("cat-file", "-e", f"{revision}:{path}"):
            return None
        return self._git("show", f"{revision}:{path}")

    def fast_forward(self, commit: str) -> None:
        self._git("merge", "-q", "--ff-only", commit)

    def move_back(self, commit: str) -> None:
        """Point the current branch and the working tree at an earlier ``commit``."""
        self._git("reset", "-q", "--hard", commit)
