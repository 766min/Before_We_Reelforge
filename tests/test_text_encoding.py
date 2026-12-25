"""Catch locale-dependent text I/O even on UTF-8 development machines."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _argument(call: ast.Call, name: str, index: int) -> ast.expr | None:
    if len(call.args) > index:
        return call.args[index]
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _implicit_encoding(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in {"read_text", "write_text"}:
        index = 0 if func.attr == "read_text" else 1
    elif isinstance(func, ast.Name) and func.id == "open":
        mode = _argument(call, "mode", 1)
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "b" in mode.value:
            return False
        index = 3
    else:
        return False
    encoding = _argument(call, "encoding", index)
    return encoding is None or (isinstance(encoding, ast.Constant) and encoding.value is None)


def test_project_text_files_use_explicit_encoding() -> None:
    missing = []
    for directory in ("src", "tests", "scripts"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _implicit_encoding(node):
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not missing, 'Specify encoding="utf-8" for text files:\n' + "\n".join(missing)
