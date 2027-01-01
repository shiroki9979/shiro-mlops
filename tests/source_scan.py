"""Scan the repository's Python modules for architecture-boundary tests."""

import ast
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")
REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def scan_sources(directory: Path, find: Callable[[Path, str], list[T]]) -> dict[str, list[T]]:
    """Run ``find(path, source)`` on each module under ``directory``; return the files it flags.

    Keys are paths relative to the repository root. Raises AssertionError when
    ``directory`` has no modules, so a moved package cannot make a boundary test pass
    vacuously.
    """
    paths = sorted(directory.rglob("*.py"))
    assert paths, f"no Python modules under {directory}; the scan would pass vacuously"
    found = {
        str(path.relative_to(REPO_ROOT)): find(path, path.read_text(encoding="utf-8"))
        for path in paths
    }
    return {path: items for path, items in found.items() if items}


def package_of(path: Path) -> str:
    """The package a module under ``src/`` belongs to, which its relative imports start from."""
    return ".".join(path.parent.relative_to(SRC_DIR).parts)


def direct_imports(source: str, package: str) -> list[str]:
    """Every module and name ``source`` imports directly, in full; ``package`` resolves relative ones.

    ``from a import b`` yields both ``a`` and ``a.b``, since ``b`` may be a module.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = (
                _resolve_relative(node.module, node.level, package)
                if node.level
                else node.module or ""
            )
            found.extend([module, *(f"{module}.{alias.name}" for alias in node.names)])
    return found


def forbidden_imports(source: str, package: str, forbidden: Iterable[str]) -> list[str]:
    """The direct imports of ``source`` that are, or lie inside, one of the ``forbidden`` modules."""
    prefixes = tuple(forbidden)
    return [
        name
        for name in direct_imports(source, package)
        if any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)
    ]


def _resolve_relative(module: str | None, level: int, package: str) -> str:
    base = package.split(".")
    if level > 1:
        base = base[: -(level - 1)]
    return ".".join([*base, module] if module else base)
