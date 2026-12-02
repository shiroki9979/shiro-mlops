"""The dependency direction of the research workspace (ADR-0011)."""

import ast
from pathlib import Path


def test_src_never_imports_lab() -> None:
    """ADR-0011: dependency direction is strictly lab -> shiro_mlops; src/ never imports lab."""
    src_dir = Path(__file__).resolve().parents[2] / "src"
    offenders: list[str] = []
    for path in src_dir.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                alias.name.split(".")[0] == "lab" for alias in node.names
            ):
                offenders.append(str(path.relative_to(src_dir)))
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.level == 0
                and node.module.split(".")[0] == "lab"
            ):
                offenders.append(str(path.relative_to(src_dir)))

    assert offenders == []
