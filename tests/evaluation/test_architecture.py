import ast
import sys
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import pytest


def test_guard_rejects_invalid_dependencies() -> None:
    for code in (
        "from . import workflow",
        "from reelforge.evaluation.workflow import decide",
        "import adapters.storyboards",
        "from langchain_openai import ChatOpenAI",
        "from .. import graph",
        "from storyboard import pilot",
    ):
        with pytest.raises(AssertionError):
            check_layers({"domain": code})
    with pytest.raises(CycleError):
        check_layers({"domain": "from . import domain"})


LAYERS = {
    "domain": set(),
    "scoring": set(),
    "versions": set(),
    "application": {"domain"},
    "wire": {"application", "domain"},
    "til": {"application", "domain"},
    "persona": {"application", "domain", "scoring"},
    "revision": {"domain", "persona", "til", "scoring"},
    "workflow": {"domain", "persona", "revision", "scoring"},
    "__init__": {"domain", "application", "wire"},
}


def imports(code: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            if base in {".", "reelforge.evaluation", "storyboard"}:
                for item in node.names:
                    yield f"{base.rstrip('.')}.{item.name}"
            else:
                yield base


def check_layers(sources: dict[str, str]) -> None:
    graph: dict[str, set[str]] = {}
    for module, code in sources.items():
        deps: set[str] = set()
        graph[module] = deps
        for name in imports(code):
            if name.split(".")[0] in sys.stdlib_module_names:
                continue
            if module == "persona" and name == "storyboard.pilot":
                continue
            local = name.removeprefix("reelforge.evaluation.")
            if name.startswith("."):
                local = name[1:]
            else:
                assert local != name, (module, name)
            deps.add(local)
    TopologicalSorter(graph).prepare()
    for module, deps in graph.items():
        assert deps <= LAYERS[module], (module, deps - LAYERS[module])


def test_evaluation_layers() -> None:
    root = Path(__file__).resolve().parents[2] / "src/reelforge/evaluation"
    sources = {
        path.relative_to(root).with_suffix("").as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*.py")
    }
    assert sources.keys() == LAYERS.keys()
    check_layers(sources)
