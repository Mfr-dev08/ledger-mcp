"""Project-wide rules, checked by reading the source code."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted(
    path
    for pattern in ("*.py", "ledger_mcp/*.py", "scripts/*.py")
    for path in ROOT.glob(pattern)
)
SQL_METHODS = {"execute", "executemany", "executescript"}


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.name)
def test_no_floating_point(path: Path) -> None:
    """Forbid float literals, ``float``, and division (``Path / "name"`` is fine)."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant):
            assert not isinstance(node.value, float), f"float at line {node.lineno}"
        elif isinstance(node, ast.Name):
            assert node.id != "float", f"float at line {node.lineno}"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            is_path = _is_text(node.right) or node.right.__class__ is ast.Name
            in_money_code = path.name in {"money.py", "engine.py", "export.py"}
            assert is_path and not in_money_code, f"division at line {node.lineno}"


@pytest.mark.parametrize(
    "path", sorted(ROOT.glob("ledger_mcp/*.py")), ids=lambda path: path.name
)
def test_mcp_sql_is_never_interpolated(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in SQL_METHODS
        ):
            fixed = isinstance(node.args[0], ast.Constant | ast.Name)
            assert fixed, f"dynamic SQL at line {node.lineno}"
